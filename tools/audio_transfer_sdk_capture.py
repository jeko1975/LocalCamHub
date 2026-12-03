# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Measure the audio-prompt file transfer data phase of the original HCNetSDK (loopback).

NOT part of the runtime package and never imported by it. Functions:
NET_DVR_StartUploadAudio, NET_DVR_StartDownloadAudio, NET_DVR_GetAudioProgress,
NET_DVR_StopAudioOperate. The SDK only talks to the loopback FakeDevice of
tools/sdk_oracle.py; files are synthetic WAVs in a temporary folder outside the repo.

    python tools/audio_transfer_sdk_capture.py --sdk-dir <SDK folder outside the repo>

Device -> SDK messages are scripted per scenario (block = BE32 size incl. 8-byte header,
BE32 kind, payload). Writes test_audio_transfer_sdk_fixtures.json atomically after a
complete capture; a refused bench login writes nothing and exits with 2. Each scenario's
scratch folder (``lch-audio-transfer-*`` in %TEMP%) is removed when the scenario ends.
"""
from __future__ import annotations
import argparse
import ctypes as C
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'tools'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
import sdk_oracle as o  # noqa: E402
import capture_io as cio  # noqa: E402

UPLOAD, DOWNLOAD = 0x111249, 0x11124A


def synthetic_wav(frames, rate=8000, channels=1, width=2, seed=13):
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as handle:
        handle.setnchannels(channels); handle.setsampwidth(width); handle.setframerate(rate)
        handle.writeframes(bytes((i * seed + 5) & 255 for i in range(frames * channels * width)))
    return buffer.getvalue()


def block(kind, payload=b''):
    return struct.pack('!2I', 8 + len(payload), kind) + payload


class TransferDevice(o.FakeDevice):
    """ACKs the transfer start, then sends ``script`` (list of (delay_s, bytes)) while
    recording every byte the SDK sends on that connection with its arrival time."""
    def __init__(self, script, ack=None, listen=4.0):
        self.script, self.ack, self.listen = script, ack or o.frame(1, 1), listen
        self.stream, self.arrivals, self.sent_script = bytearray(), [], 0
        super().__init__()

    def _serve(self, conn):
        conn.settimeout(8); step = 0
        try:
            while True:
                head = o.exact(conn, 16)
                if head is None:
                    return
                size = struct.unpack_from('!I', head)[0]
                packet = head + (o.exact(conn, size - 16) or b'')
                command = struct.unpack_from('!I', packet, 12)[0]
                with self.lock:
                    self.requests.append((time.monotonic(), command, packet))
                if command == o.LOGIN:
                    conn.sendall(self.login.reply(step, packet)); step += 1; continue
                if command in (UPLOAD, DOWNLOAD):
                    conn.sendall(self.ack); self._transfer(conn); return
                conn.sendall(self.default)
        except OSError:
            return
        finally:
            conn.close()

    def _transfer(self, conn):
        t0 = time.monotonic()
        def pump():
            for delay, data in self.script:
                time.sleep(delay)
                try:
                    conn.sendall(data); self.sent_script += 1
                except OSError:
                    return
        threading.Thread(target=pump, daemon=True).start()
        conn.settimeout(.2)
        while time.monotonic() - t0 < self.listen:
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                self.arrivals.append(('reset', round(time.monotonic() - t0, 2))); return
            if not chunk:
                self.arrivals.append(('eof', round(time.monotonic() - t0, 2))); return
            self.arrivals.append((round(time.monotonic() - t0, 2), len(chunk))); self.stream.extend(chunk)


def split_chunks(stream):
    """SDK upload chunks: BE32 (4 + n) then n file bytes."""
    chunks, offset = [], 0
    while offset + 4 <= len(stream):
        size = struct.unpack_from('!I', stream, offset)[0]
        if size < 4 or offset + size > len(stream):
            return chunks, len(stream) - offset
        chunks.append(bytes(stream[offset + 4:offset + size])); offset += size
    return chunks, len(stream) - offset


def run(sdk, mode, script, wav=b'', polls=8, poll_gap=.25, ack=None, listen=None, number=6):
    # One scratch folder per scenario, removed when the scenario ends (also on errors).
    with tempfile.TemporaryDirectory(prefix='lch-audio-transfer-', ignore_cleanup_errors=True) as folder:
        return _run(sdk, folder, mode, script, wav, polls, poll_gap, ack, listen, number)


def _run(sdk, folder, mode, script, wav, polls, poll_gap, ack, listen, number):
    device = TransferDevice(script, ack, listen or (polls * poll_gap + 1.5))
    out = {'mode': mode}
    try:
        with sdk.login(device) as uid:
            device.take()
            progress = sdk.fn('NET_DVR_GetAudioProgress', [o.I32], o.I32)
            stop = sdk.fn('NET_DVR_StopAudioOperate', [o.I32], o.I32)
            if mode == 'upload':
                path = os.path.join(folder, 'synthetic.wav'); Path(path).write_bytes(wav)
                handle = sdk.fn('NET_DVR_StartUploadAudio', [o.I32, o.U32, o.U32, C.c_char_p], o.I32)(uid, number, 0, path.encode('mbcs'))
            else:
                path = os.path.join(folder, 'download.wav')
                handle = sdk.fn('NET_DVR_StartDownloadAudio', [o.I32, o.U32, C.c_char_p], o.I32)(uid, number, path.encode('mbcs'))
            out['handle_ok'] = handle >= 0; out['start_error'] = sdk.last_error()
            series = []
            for _ in range(polls):
                time.sleep(poll_gap); series.append(progress(handle))
            out['progress'] = series
            out['stop'] = bool(stop(handle)); out['stop_error'] = sdk.last_error()
            time.sleep(.5)
            out['progress_after_stop'] = progress(handle); out['progress_after_stop_error'] = sdk.last_error()
            out['stop_again'] = bool(stop(handle)); out['stop_again_error'] = sdk.last_error()
            out['requests_after_start'] = [{'command': '0x%x' % f['command'], 'size': f['size'], 'tail_hex': f['tail'].hex()}
                                           for f in (o.request_fields(p) for p in device.take()) if f['command'] not in (o.LOGIN, o.LOGOUT)]
            if mode == 'download':
                out['file_hex'] = Path(path).read_bytes().hex() if os.path.exists(path) else None
    finally:
        device.close()
    out['script_hex'] = [data.hex() for _, data in script]; out['script_delivered'] = device.sent_script
    out['arrivals'] = device.arrivals
    if mode == 'upload':
        chunks, rest = split_chunks(device.stream)
        out['chunk_sizes'] = [len(c) for c in chunks]; out['chunk_rest_bytes'] = rest
        out['chunks_concatenate_to_file'] = b''.join(chunks) == wav
        out['wav_hex'] = wav.hex()
    return out


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    o.add_bench_arguments(parser)
    parser.add_argument('--out', default=str(ROOT / 'tests' / 'fixtures' / 'test_audio_transfer_sdk_fixtures.json'))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.relay_ini or args.relay_camera:
        raise SystemExit('The audio transfer capture never uses relay mode.')
    sdk = o.Sdk.load(args.sdk_dir, log_dir=args.sdk_log_dir)
    ready = block(3)
    small, large = synthetic_wav(1500), synthetic_wav(5000, seed=29)
    fixture = {'generated_by': 'tools/audio_transfer_sdk_capture.py', 'reference_dll_sha256': sdk.dll_sha256,
               'captured_on': time.strftime('%Y-%m-%d'), 'loopback_peer_only': True, 'camera_contacted': False,
               'synthetic_only': True}
    try:
        upload = {
            'no_device_message': run(sdk, 'upload', [], small, polls=6),
            'ready_x3': run(sdk, 'upload', [(.3, ready)] * 3, small),
            'ready_x5_small_file': run(sdk, 'upload', [(.3, ready)] * 5, small),
            'ready_x11_large_file': run(sdk, 'upload', [(.25, ready)] * 11, large, polls=14),
            'ready_then_kind1': run(sdk, 'upload', [(.3, ready), (.3, block(1))], small),
            'kind0_first': run(sdk, 'upload', [(.3, block(0))], small, polls=4),
            'ready_with_payload': run(sdk, 'upload', [(.3, block(3, b'\0\0\0\0'))], small, polls=4),
            'header_only_frame': run(sdk, 'upload', [(.3, o.frame(1, 1))], small, polls=4),
        }
        fixture['upload'] = upload
        fixture['upload_end_kinds'] = {}
        for kind in (1, 2, 4, 5, 19, 20, 21, 22, 25, 26):
            row = run(sdk, 'upload', [(.25, block(kind))], small, polls=3)
            fixture['upload_end_kinds'][str(kind)] = {'progress': row['progress'], 'chunk_sizes': row['chunk_sizes'],
                                                      'arrivals': row['arrivals']}
        data = synthetic_wav(1500, seed=41)
        pieces = [data[i:i + 1024] for i in range(0, len(data), 1024)]
        fixture['download'] = {
            'data_blocks': run(sdk, 'download', [(.3, block(20, p)) for p in pieces]),
            'data_then_kind21': run(sdk, 'download', [(.3, block(20, p)) for p in pieces] + [(.3, block(21))]),
            'kind19_before_data': run(sdk, 'download', [(.3, block(19, struct.pack('!I', len(data))))] + [(.3, block(20, p)) for p in pieces]),
            'kind3_first': run(sdk, 'download', [(.3, block(3))] + [(.3, block(20, p)) for p in pieces]),
            'ack_returned_word_size': run(sdk, 'download', [(.3, block(20, p)) for p in pieces], ack=o.frame(1, 1, b'', len(data))),
            'data_then_device_close': run(sdk, 'download', [(.3, block(20, p)) for p in pieces], listen=1.2, polls=10),
        }
        fixture['download_data_hex'] = data.hex()
    except o.LoginUnavailable as error:
        sdk.cleanup()
        return cio.login_failed(error)
    progress = sdk.fn('NET_DVR_GetAudioProgress', [o.I32], o.I32)
    stop = sdk.fn('NET_DVR_StopAudioOperate', [o.I32], o.I32)
    fixture['invalid_handle'] = {'progress': progress(77), 'progress_error': sdk.last_error(),
                                 'stop': bool(stop(77)), 'stop_error': sdk.last_error()}
    sdk.cleanup()
    cio.write_json_atomic(args.out, fixture, indent=1, sort_keys=True)
    print('written', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
