# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capture black-box fixtures of the SDK "G722" codec (G.722.1-class, 16 kHz).

NOT part of the runtime package. Only the pure local codec functions
NET_DVR_Init/Encode/ReleaseG722Encoder and NET_DVR_Init/Decode/ReleaseG722Decoder
are called through ctypes (plus NET_DVR_Init/Cleanup done by the loader). No login,
no socket, no camera, no audio device. Inputs are the deterministic synthetic
vectors of audio_codec_test_support.py; only hashes and a few short vectors are
stored. The DLL binary itself is never inspected (input/output only).

    python tools/g7221_sdk_capture.py --sdk-dir <SDK folder outside the repo>

Writes test_g7221_sdk_fixtures.json.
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
import capture_io as cio  # noqa: E402
import audio_sdk_capture as cap  # noqa: E402
import audio_codec_test_support as vectors  # noqa: E402

CALL_PCM_BYTES = 1280
PACKET_BYTES = 80
FRAME_BYTES = 40
FRAME_SAMPLES = 320


def short_hash(data):
    return vectors.sha256(data)[:16]


class Probe:
    """Thin ctypes wrapper over the six SDK G722 functions."""
    def __init__(self, sdk):
        self.sdk, self.c = sdk, cap.Codecs(sdk)

    def encoder(self):
        info = cap.EncInfo(); info.in_frame_size = 0xDEADBEEF
        handle = self.c.g722_enc_init(C.byref(info))
        if not handle:
            raise SystemExit('G722 encoder init failed (%d)' % self.sdk.last_error())
        return handle, info.in_frame_size

    def encode(self, handle, pcm, tail=0):
        inb, out = cap._buffer(pcm, tail), cap._buffer(fill=0xAA)
        param = cap.EncParam(); param.in_buf = C.addressof(inb); param.out_buf = C.addressof(out)
        if not self.c.g722_enc(handle, C.byref(param)):
            raise SystemExit('G722 encode failed (%d)' % self.sdk.last_error())
        if param.out_frame_size != PACKET_BYTES or cap._written(out, 0xAA) > PACKET_BYTES:
            raise SystemExit('G722 encoder wrote an unexpected size.')
        return bytes(out)[:PACKET_BYTES]

    def encode_stream(self, samples, tail=0):
        pcm = struct.pack('<%dh' % len(samples), *samples)
        handle, _ = self.encoder()
        try:
            return [self.encode(handle, pcm[i:i + CALL_PCM_BYTES], tail) for i in range(0, len(pcm), CALL_PCM_BYTES)]
        finally:
            self.c.g722_enc_rel(handle)

    def decoder(self):
        handle = self.c.g722_dec_init()
        if not handle:
            raise SystemExit('G722 decoder init failed (%d)' % self.sdk.last_error())
        return handle

    def decode_raw(self, handle, data, size=None):
        inb, out = cap._buffer(data), cap._buffer(fill=0xAA)
        param = cap.DecParam(); param.in_buf = C.addressof(inb); param.out_buf = C.addressof(out)
        param.in_data_size = len(data) if size is None else size
        ok = bool(self.c.g722_dec(handle, C.byref(param)))
        return {'ok': ok, 'error': self.sdk.last_error(), 'proc': param.proc_data_size,
                'out': param.out_frame_size, 'written': cap._written(out, 0xAA), 'pcm': bytes(out)[:param.out_frame_size]}

    def decode_stream(self, data):
        handle = self.decoder()
        try:
            out = []
            for i in range(0, len(data), PACKET_BYTES):
                result = self.decode_raw(handle, data[i:i + PACKET_BYTES])
                if not result['ok'] or (result['proc'], result['out'], result['written']) != (PACKET_BYTES, CALL_PCM_BYTES, CALL_PCM_BYTES):
                    raise SystemExit('G722 decode failed or wrote an unexpected size.')
                out.append(result['pcm'])
            return out
        finally:
            self.c.g722_dec_rel(handle)


def frames_of(packets):
    data = b''.join(packets)
    return [data[i:i + FRAME_BYTES] for i in range(0, len(data), FRAME_BYTES)]


def framing(probe):
    """Experiments that identify the frame structure (no codec knowledge needed)."""
    out = {}
    handle, size = probe.encoder(); probe.c.g722_enc_rel(handle)
    out['encoder_in_frame_size'] = size
    silence_frame = frames_of(probe.encode_stream([0] * 640))[0]
    shift = {}
    for name, spec in (('noise', {'kind': 'noise', 'seed': 4711}),
                       ('sine700', {'kind': 'sine', 'freq': 700, 'amp': 9000, 'rate': 16000})):
        signal = vectors.samples(spec, 640 * 4)
        plain = frames_of(probe.encode_stream(signal))
        delayed = frames_of(probe.encode_stream([0] * 320 + signal[:-320]))
        shift[name] = {'first_frame_is_silence_frame': delayed[0] == silence_frame,
                       'delayed_frames_equal_plain_frames': [delayed[i + 1] == plain[i] for i in range(len(plain) - 1)]}
    out['encoder_320_sample_delay'] = shift
    base = vectors.samples({'kind': 'noise', 'seed': 4711}, 640 * 3)
    reference = frames_of(probe.encode_stream(base))
    perturbation = []
    for position in (0, 100, 319, 320, 500, 640, 700, 959, 960, 1279, 1500, 1919):
        changed = list(base); changed[position] ^= 0x1000
        frames = frames_of(probe.encode_stream(changed))
        perturbation.append({'sample': position, 'changed_frames': [i for i, item in enumerate(frames) if item != reference[i]]})
    out['encoder_single_sample_perturbation'] = perturbation
    pcm = struct.pack('<640h', *base[:640])
    first, _ = probe.encoder(); second, _ = probe.encoder()
    try:
        out['encoder_ignores_bytes_after_1280'] = probe.encode(first, pcm, 0x55) == probe.encode(second, pcm, 0x00)
    finally:
        probe.c.g722_enc_rel(first); probe.c.g722_enc_rel(second)
    # two interleaved encoders: independent state per handle
    signal = vectors.samples({'kind': 'noise', 'seed': 99}, 640 * 4)
    raw = struct.pack('<%dh' % len(signal), *signal)
    a, _ = probe.encoder(); b, _ = probe.encoder()
    try:
        mixed = []
        for i in range(0, len(raw), CALL_PCM_BYTES):
            mixed.append(probe.encode(a, raw[i:i + CALL_PCM_BYTES])); probe.encode(b, bytes(CALL_PCM_BYTES))
    finally:
        probe.c.g722_enc_rel(a); probe.c.g722_enc_rel(b)
    out['encoder_handles_independent'] = mixed == probe.encode_stream(signal)
    out['encoder_deterministic_across_handles'] = probe.encode_stream(signal) == probe.encode_stream(signal)
    # decoder
    sizes = []
    for size in (0, 39, 40, 41, 79, 80, 81, 120, 160):
        handle = probe.decoder()
        try:
            result = probe.decode_raw(handle, vectors.code_bytes(5, 160), size)
        finally:
            probe.c.g722_dec_rel(handle)
        sizes.append({'in_data_size': size, 'ok': result['ok'], 'error': 0 if result['ok'] else result['error'],
                      'proc_data_size': result['proc'], 'out_frame_size': result['out'], 'bytes_written': result['written']})
    out['decoder_in_data_sizes'] = sizes
    encoded = b''.join(probe.encode_stream(vectors.samples({'kind': 'noise', 'seed': 4711}, 640 * 3)))
    decoded = b''.join(probe.decode_stream(encoded))
    flips = []
    for byte in (0, 20, 39, 40, 60, 79, 80, 119):
        changed = bytearray(encoded); changed[byte] ^= 0x80
        result = b''.join(probe.decode_stream(bytes(changed)))
        flips.append({'byte': byte, 'mask': 0x80, 'changed_320_sample_blocks': [
            i for i in range(len(decoded) // 640) if decoded[i * 640:(i + 1) * 640] != result[i * 640:(i + 1) * 640]]})
    out['decoder_single_bit_flip'] = flips
    random = vectors.code_bytes(2024, PACKET_BYTES * 4)
    a, b = probe.decoder(), probe.decoder()
    try:
        mixed = []
        for i in range(0, len(random), PACKET_BYTES):
            mixed.append(probe.decode_raw(a, random[i:i + PACKET_BYTES])['pcm']); probe.decode_raw(b, bytes(PACKET_BYTES))
    finally:
        probe.c.g722_dec_rel(a); probe.c.g722_dec_rel(b)
    out['decoder_handles_independent'] = mixed == probe.decode_stream(random)
    # end-to-end delay: lag that maximises the input/output correlation of a sweep
    sweep = vectors.samples({'kind': 'sweep', 'f0': 200, 'f1': 3000, 'amp': 12000, 'rate': 16000}, 640 * 8)
    pcm = b''.join(probe.decode_stream(b''.join(probe.encode_stream(sweep))))
    output = struct.unpack('<%dh' % (len(pcm) // 2), pcm)
    lag = max(range(0, 700), key=lambda d: sum(sweep[n] * output[n + d] for n in range(640, 2560)))
    gain = sum(sweep[n] * output[n + lag] for n in range(640, 4000)) / sum(sweep[n] ** 2 for n in range(640, 4000))
    out['end_to_end_delay_samples'] = lag
    out['end_to_end_gain_permille'] = round(gain * 1000)
    out['decoder_deterministic_across_handles'] = probe.decode_stream(random) == probe.decode_stream(random)
    return out


def sensitivity(probe, packet):
    """Bit mask (SDK byte order, MSB of each byte first) of the bits of the first
    40-byte frame whose inversion changes the decoder output of the packet."""
    reference = probe.decode_stream(packet)
    mask = bytearray(FRAME_BYTES)
    for bit in range(FRAME_BYTES * 8):
        changed = bytearray(packet); changed[bit // 8] ^= 0x80 >> (bit % 8)
        if probe.decode_stream(bytes(changed)) != reference:
            mask[bit // 8] |= 0x80 >> (bit % 8)
    return bytes(mask)


def encoder_cases(probe):
    result = []
    for case in vectors.G7221_ENCODER_CASES:
        samples = vectors.samples(case['spec'], case['calls'] * 640)
        packets = probe.encode_stream(samples)
        decoded = probe.decode_stream(b''.join(packets))
        result.append({'name': case['name'], 'calls': case['calls'],
                       'first_packet_hex': packets[0].hex(), 'last_packet_hex': packets[-1].hex(),
                       'packets_sha256': vectors.sha256(b''.join(packets)),
                       'packet_sha256_16': [short_hash(item) for item in packets],
                       'decoded_head_hex': decoded[0][:64].hex(),
                       'decoded_sha256': vectors.sha256(b''.join(decoded)),
                       'decoded_call_sha256_16': [short_hash(item) for item in decoded]})
    return result


def decoder_cases(probe):
    result = []
    for case in vectors.G7221_DECODER_CASES:
        data = vectors.decoder_input(dict(case, frames=case['calls']), PACKET_BYTES)
        decoded = probe.decode_stream(data)
        result.append({'name': case['name'], 'calls': case['calls'],
                       'decoded_head_hex': decoded[0][:64].hex(),
                       'decoded_sha256': vectors.sha256(b''.join(decoded)),
                       'decoded_call_sha256_16': [short_hash(item) for item in decoded]})
    return result


def masks(probe):
    out = []
    for name, spec in (('silence', {'kind': 'silence'}),
                       ('sine1k', {'kind': 'sine', 'freq': 1000, 'amp': 10000, 'rate': 16000}),
                       ('noise_quiet', {'kind': 'noise', 'seed': 2718, 'shift': 8})):
        packet = probe.encode_stream(vectors.samples(spec, 640))[0]
        out.append({'name': name, 'packet_hex': packet.hex(), 'first_frame_sensitive_bits_hex': sensitivity(probe, packet).hex()})
    return out


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--sdk-dir', required=True)
    parser.add_argument('--out', default=str(ROOT / 'tests' / 'fixtures' / 'test_g7221_sdk_fixtures.json'))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    sdk = o.Sdk.load(args.sdk_dir)
    probe = Probe(sdk)
    fixture = {'generated_by': 'tools/g7221_sdk_capture.py', 'reference_dll_sha256': sdk.dll_sha256,
               'captured_on': time.strftime('%Y-%m-%d'), 'synthetic_inputs_only': True, 'camera_contacted': False,
               'functions': ['NET_DVR_InitG722Encoder', 'NET_DVR_EncodeG722Frame', 'NET_DVR_ReleaseG722Encoder',
                             'NET_DVR_InitG722Decoder', 'NET_DVR_DecodeG722Frame', 'NET_DVR_ReleaseG722Decoder'],
               'framing': framing(probe), 'bit_sensitivity': masks(probe),
               'encoder': encoder_cases(probe), 'decoder': decoder_cases(probe)}
    sdk.cleanup()
    cio.write_json_atomic(args.out, fixture, indent=1, sort_keys=True)
    print('written', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
