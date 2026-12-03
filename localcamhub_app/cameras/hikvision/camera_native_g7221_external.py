# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Optional external G.722.1 (Siren 7, 16 kbit/s) codec for the SDK "G722" voice codec.

LocalCamHub contains no G.722.1 implementation. The owner may build and install a
separate program outside this package (under Polycom's G.722.1/Siren licence);
this module talks to it at arm's length, only through the stdin/stdout pipes of
a child process. The program is never loaded in-process, never searched on PATH
and never downloaded; nothing of it is distributed with LocalCamHub.

Pipe protocol, version 1 (all integers big-endian; one request, then exactly one
response, except for ``Q``):

    request  = op (1 byte ASCII) + rate (1 byte, kbit/s, always 16) + length (2) + payload
    response = status (1 byte, 0 = ok) + op (same byte) + length (2) + payload

    H  length 0     -> payload: identification, 10..64 ASCII bytes starting b'G7221PIPE1'
    E  640 bytes    -> 40 bytes   one 20 ms frame: 320 samples PCM16LE, 16 kHz ->
                                   320 bits, first-transmitted bit = MSB of byte 0
                                   (G.722.1 Annex A octet order); encoder state kept
    D  40 bytes     -> 640 bytes  one frame, same bit order -> 320 samples PCM16LE;
                                   decoder state kept (overlap-add, noise-fill state)
    R  length 0     -> length 0   reset encoder and decoder to the start state
    Q  length 0     -> no response; the program exits

A nonzero status carries no payload; this module then stops the program. The
encoder and decoder of one program instance are independent; this module uses one
instance per ``G7221ExternalEncoder`` / ``G7221ExternalDecoder`` object.

SDK view kept on the Python side (measured, see camera_native_g7221): one SDK call
is 1280 PCM bytes <-> 80 bytes = two consecutive frames; the SDK stores each
frame as little-endian 16-bit words, so the external (Annex A) order is word-
swapped. The SDK decoder needs at least 80 bytes (else error 17,
NET_DVR_PARAMETER_ERROR), consumes exactly 80 and writes 1280.

Robustness: every exchange has a deadline; responses are read into a bounded
buffer; any timeout, crash, wrong status/op/length or surplus output stops the
program and raises. A call never retries after it has sent anything: the program
is (re)started only at the start of a call, before the first byte is written, and
a restart begins from the start state (``restarts`` counts them).
"""
from __future__ import annotations
import json
from pathlib import Path
import struct
import subprocess
import threading
import time
from localcamhub_app.cameras.hikvision import camera_native_g7221 as framing
from localcamhub_app.cameras.hikvision.camera_native_audio import AudioCodecError, _data

PROTOCOL_ID = b'G7221PIPE1'
RATE_KBPS = 16
SDK_PARAMETER_ERROR = 17
DEFAULT_TIMEOUT = 2.0
START_TIMEOUT = 10.0
MAX_BUFFER = 4096
ROOT = Path(__file__).resolve().parents[3]
_REQUEST = struct.Struct('!cBH')    # op, rate kbit/s, payload length
_RESPONSE = struct.Struct('!BcH')   # status, op, payload length
_EXPECTED = {b'H': None, b'E': framing.FRAME_BYTES, b'D': framing.FRAME_SAMPLES * 2, b'R': 0}


class G7221ExternalError(AudioCodecError):
    """External codec refused, unavailable or failed. ``sdk_error`` is the SDK error
    code of the equivalent SDK failure when one was measured (17), else None."""
    def __init__(self, message, sdk_error=None):
        super().__init__(message)
        self.sdk_error = sdk_error


def _inside_repository(path):
    return path == ROOT or ROOT in path.parents


def checked_executable(executable):
    """Absolute, existing file outside the source tree; no PATH lookup."""
    if not isinstance(executable, (str, Path)) or not str(executable):
        raise G7221ExternalError('The external G.722.1 program must be an explicit path.')
    path = Path(executable)
    if not path.is_absolute():
        raise G7221ExternalError('The external G.722.1 program path must be absolute.')
    path = path.resolve()
    if not path.is_file():
        raise G7221ExternalError('The external G.722.1 program does not exist.')
    if _inside_repository(path):
        raise G7221ExternalError('The external G.722.1 program must live outside the LocalCamHub tree.')
    return path


def executable_from_config(config_path):
    """Read ``{"g7221_executable": "<absolute path>"}`` from a JSON file kept in the
    protected server data directory (outside the source tree)."""
    if not isinstance(config_path, (str, Path)):
        raise G7221ExternalError('Configuration path required.')
    path = Path(config_path)
    if not path.is_absolute() or not path.is_file() or _inside_repository(path.resolve()):
        raise G7221ExternalError('The codec configuration must be an absolute file outside the source tree.')
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig'))['g7221_executable']
    except (OSError, ValueError, KeyError, TypeError):
        raise G7221ExternalError('Invalid codec configuration.') from None
    if not isinstance(value, str):
        raise G7221ExternalError('Invalid codec configuration.')
    return checked_executable(value)


class _Program:
    """One child process and its bounded stdout reader."""
    def __init__(self, command):
        try:
            self.process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError:
            raise G7221ExternalError('The external G.722.1 program could not be started.') from None
        self.buffer = bytearray()
        self.overflow = self.eof = False
        self.condition = threading.Condition()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        stream = self.process.stdout
        try:
            while True:
                chunk = stream.read(MAX_BUFFER)
                if not chunk:
                    break
                with self.condition:
                    self.buffer += chunk
                    if len(self.buffer) > MAX_BUFFER:
                        self.overflow = True
                        self.buffer.clear()
                    self.condition.notify_all()
                    if self.overflow:
                        break
        except (OSError, ValueError):
            pass
        with self.condition:
            self.eof = True
            self.condition.notify_all()

    def alive(self):
        return self.process.poll() is None and not self.eof and not self.overflow

    def write(self, data):
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except (OSError, ValueError):
            raise G7221ExternalError('The external G.722.1 program stopped accepting input.') from None

    def take(self, count, deadline):
        with self.condition:
            while len(self.buffer) < count:
                if self.overflow:
                    raise G7221ExternalError('The external G.722.1 program sent unrequested output.')
                if self.eof:
                    raise G7221ExternalError('The external G.722.1 program exited during an exchange.')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise G7221ExternalError('The external G.722.1 program did not answer in time.')
                self.condition.wait(remaining)
            data = bytes(self.buffer[:count])
            del self.buffer[:count]
            return data

    def surplus(self):
        with self.condition:
            return bool(self.buffer) or self.overflow

    def stop(self, polite):
        if polite and self.process.poll() is None:
            try:
                self.write(_REQUEST.pack(b'Q', RATE_KBPS, 0))
                self.process.stdin.close()
                self.process.wait(timeout=1)
            except (G7221ExternalError, OSError, ValueError, subprocess.TimeoutExpired):
                pass
        if self.process.poll() is None:
            self.process.kill()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        self.reader.join(timeout=1)


class _ExternalCodec:
    def __init__(self, executable, *, arguments=(), timeout=DEFAULT_TIMEOUT, start_timeout=START_TIMEOUT):
        path = checked_executable(executable)
        if not isinstance(arguments, (tuple, list)) or not all(isinstance(item, str) for item in arguments):
            raise G7221ExternalError('Program arguments must be a list of strings.')
        for value in (timeout, start_timeout):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value <= 60:
                raise G7221ExternalError('Timeouts must be between 0 and 60 seconds.')
        self._command = [str(path)] + list(arguments)
        self._timeout, self._start_timeout = float(timeout), float(start_timeout)
        self._program = None
        self._lock = threading.Lock()
        self._closed = False
        self.restarts = -1
        self.program_id = None

    # lifecycle -------------------------------------------------------------
    def _ensure(self):
        if self._closed:
            raise G7221ExternalError('The external G.722.1 codec is closed.')
        if self._program is not None and self._program.alive() and not self._program.surplus():
            return
        self._discard()
        self._program = _Program(self._command)
        self.restarts += 1
        try:
            identification = self._exchange(b'H', b'', deadline=time.monotonic() + self._start_timeout)
        except G7221ExternalError:
            self._discard()
            raise
        if not (10 <= len(identification) <= 64 and identification.startswith(PROTOCOL_ID)
                and all(32 <= byte < 127 for byte in identification)):
            self._discard()
            raise G7221ExternalError('The external program does not speak the G.722.1 pipe protocol.')
        self.program_id = identification.decode('ascii')

    def _discard(self):
        program, self._program = self._program, None
        if program is not None:
            program.stop(polite=False)

    def _exchange(self, op, payload, deadline=None):
        program = self._program
        program.write(_REQUEST.pack(op, RATE_KBPS, len(payload)) + payload)
        deadline = time.monotonic() + self._timeout if deadline is None else deadline
        status, echoed, length = _RESPONSE.unpack(program.take(_RESPONSE.size, deadline))
        if status:
            raise G7221ExternalError('The external G.722.1 program reported an error.')
        expected = _EXPECTED[op]
        if echoed != op or (expected is None and not 10 <= length <= 64) or (expected is not None and length != expected):
            raise G7221ExternalError('The external G.722.1 program answered with a wrong size.')
        return program.take(length, deadline)

    def _call(self, requests):
        """Run one SDK-level call. Restart only before the first byte is written;
        after that any failure stops the program and raises (no retry)."""
        with self._lock:
            self._ensure()
            try:
                out = [self._exchange(op, payload) for op, payload in requests]
                if self._program.surplus():
                    raise G7221ExternalError('The external G.722.1 program sent unrequested output.')
                return out
            except G7221ExternalError:
                self._discard()
                raise

    def reset(self):
        """Return encoder and decoder to the start state (fresh SDK handle)."""
        self._call([(b'R', b'')])

    def close(self):
        with self._lock:
            self._closed = True
            program, self._program = self._program, None
            if program is not None:
                program.stop(polite=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class G7221ExternalEncoder(_ExternalCodec):
    """SDK NET_DVR_EncodeG722Frame equivalent: 1280 PCM bytes -> 80 bytes (SDK order)."""
    def encode_call(self, pcm):
        data = _data(pcm)
        if len(data) != framing.SDK_PCM_BYTES:
            raise G7221ExternalError('An SDK G722 call encodes exactly 1280 PCM bytes.', SDK_PARAMETER_ERROR)
        half = framing.SDK_PCM_BYTES // 2
        first, second = self._call([(b'E', data[:half]), (b'E', data[half:])])
        return framing.join_sdk_frames(framing.transmission_order_to_sdk_frame(first),
                                       framing.transmission_order_to_sdk_frame(second))


class G7221ExternalDecoder(_ExternalCodec):
    """SDK NET_DVR_DecodeG722Frame equivalent: needs >= 80 bytes (else error 17),
    consumes the first 80 (SDK order) and returns 1280 PCM bytes."""
    def decode_call(self, data):
        data = _data(data)
        if len(data) < framing.SDK_PACKET_BYTES:
            raise G7221ExternalError('An SDK G722 decode needs at least 80 bytes.', SDK_PARAMETER_ERROR)
        if len(data) > 65536:
            raise G7221ExternalError('Decoder input exceeds the bound.', SDK_PARAMETER_ERROR)
        first, second = framing.split_sdk_packet(data[:framing.SDK_PACKET_BYTES])
        out = self._call([(b'D', framing.sdk_frame_to_transmission_order(first)),
                          (b'D', framing.sdk_frame_to_transmission_order(second))])
        return b''.join(out)


# -- synthetic input vectors of the SDK capture (pure Python, part of the runtime) ------
# The same deterministic inputs tools/g7221_sdk_capture.py fed to the DLL; the test-only
# audio_codec_test_support re-exports them, so the self-test below needs no test module.

def _xorshift(seed):
    state = seed & 0xFFFFFFFF or 1
    while True:
        state ^= (state << 13) & 0xFFFFFFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFFFFFF
        yield state


def vector_samples(spec, count):
    """``count`` signed 16-bit sample values for a synthetic vector spec dict."""
    import math
    kind = spec['kind']
    rate = spec.get('rate', 8000)
    if kind == 'silence':
        return [0] * count
    if kind == 'sine':
        return [int(round(spec['amp'] * math.sin(2 * math.pi * spec['freq'] * n / rate))) for n in range(count)]
    if kind == 'sweep':
        f0, f1 = spec['f0'], spec['f1']
        out = []
        for n in range(count):
            t = n / rate
            phase = 2 * math.pi * (f0 * t + (f1 - f0) * t * t * rate / (2 * count))
            out.append(int(round(spec['amp'] * math.sin(phase))))
        return out
    if kind == 'noise':
        generator = _xorshift(spec['seed'])
        shift = spec.get('shift', 0)
        return [((next(generator) & 0xFFFF) ^ 0x8000) - 0x8000 >> shift for _ in range(count)]
    if kind == 'square':
        period = spec['period']
        return [32767 if (n // period) % 2 else -32768 for n in range(count)]
    if kind == 'ramp':
        return [((n * spec['step']) & 0xFFFF ^ 0x8000) - 0x8000 for n in range(count)]
    raise ValueError('unknown vector kind')


def vector_pcm(spec, count):
    return struct.pack('<%dh' % count, *vector_samples(spec, count))


def vector_code_bytes(seed, count):
    generator = _xorshift(seed)
    return bytes(next(generator) & 0xFF for _ in range(count))


def vector_decoder_input(case, frame_bytes):
    total = case['frames'] * frame_bytes
    if 'fill' in case:
        return bytes([case['fill']]) * total
    return vector_code_bytes(case['seed'], total)


# SDK "G722" (G.722.1-class, 16 kHz): one SDK call = 640 samples (1280 PCM bytes).
G7221_ENCODER_CASES = [
    {'name': 'silence', 'spec': {'kind': 'silence', 'rate': 16000}, 'calls': 3},
    {'name': 'full_scale_square', 'spec': {'kind': 'square', 'period': 16}, 'calls': 4},
    {'name': 'sine1k', 'spec': {'kind': 'sine', 'freq': 1000, 'amp': 10000, 'rate': 16000}, 'calls': 4},
    {'name': 'sine100_loud', 'spec': {'kind': 'sine', 'freq': 100, 'amp': 30000, 'rate': 16000}, 'calls': 4},
    {'name': 'sine6500', 'spec': {'kind': 'sine', 'freq': 6500, 'amp': 12000, 'rate': 16000}, 'calls': 4},
    {'name': 'sine_tiny', 'spec': {'kind': 'sine', 'freq': 440, 'amp': 3, 'rate': 16000}, 'calls': 3},
    {'name': 'sweep_1s', 'spec': {'kind': 'sweep', 'f0': 50, 'f1': 7900, 'amp': 16000, 'rate': 16000}, 'calls': 25},
    {'name': 'noise', 'spec': {'kind': 'noise', 'seed': 31337}, 'calls': 6},
    {'name': 'noise_quiet', 'spec': {'kind': 'noise', 'seed': 2718, 'shift': 8}, 'calls': 6},
    {'name': 'ramp', 'spec': {'kind': 'ramp', 'step': 523}, 'calls': 4},
]

G7221_DECODER_CASES = [
    {'name': 'random', 'seed': 7, 'calls': 10},
    {'name': 'random2', 'seed': 8080, 'calls': 6},
    {'name': 'zeros', 'fill': 0, 'calls': 3},
    {'name': 'ones', 'fill': 255, 'calls': 3},
]


def verify_against_sdk_fixtures(executable, fixtures_path, *, arguments=(), timeout=DEFAULT_TIMEOUT):
    """Owner self-test: run the external program on the synthetic inputs of an SDK
    fixture file (``fixtures_path``, explicit: e.g. test_g7221_sdk_fixtures.json of
    the source tree) and report, per stream, whether its output is bit-identical to
    the HCNetSDK DLL. Uses only runtime modules, so it also works from an installed
    package."""
    import hashlib
    checked_executable(executable)
    if fixtures_path is None or not str(fixtures_path):
        raise G7221ExternalError('Fixture file path required.')
    fixture = json.loads(Path(fixtures_path).read_text(encoding='utf-8'))

    def short(data):
        return hashlib.sha256(data).hexdigest()[:16]

    def first_mismatch(got, expected):
        return next((i for i, (a, b) in enumerate(zip(got, expected)) if a != b), None)

    report = {'program_id': None, 'reference_dll_sha256': fixture['reference_dll_sha256'],
              'encoder': [], 'decoder_first_packet': [], 'decoder_of_encoded': [], 'decoder': []}
    cases = {case['name']: case for case in G7221_ENCODER_CASES}
    for entry in fixture['encoder']:
        case = cases[entry['name']]
        pcm = vector_pcm(case['spec'], case['calls'] * 640)
        result = {'name': entry['name'], 'calls': entry['calls']}
        try:
            with G7221ExternalEncoder(executable, arguments=arguments, timeout=timeout) as encoder:
                packets = [encoder.encode_call(pcm[i * 1280:(i + 1) * 1280]) for i in range(entry['calls'])]
                report['program_id'] = encoder.program_id
        except G7221ExternalError as error:
            result.update(match=False, error=str(error)); report['encoder'].append(result); continue
        mismatch = first_mismatch([short(p) for p in packets], entry['packet_sha256_16'])
        result.update(match=hashlib.sha256(b''.join(packets)).hexdigest() == entry['packets_sha256'],
                      first_mismatching_call=mismatch)
        report['encoder'].append(result)
        decoded_check = {'name': entry['name']}
        if result['match']:
            try:
                with G7221ExternalDecoder(executable, arguments=arguments, timeout=timeout) as decoder:
                    decoded = [decoder.decode_call(p) for p in packets]
                decoded_check.update(match=hashlib.sha256(b''.join(decoded)).hexdigest() == entry['decoded_sha256'],
                                     first_mismatching_call=first_mismatch([short(d) for d in decoded],
                                                                           entry['decoded_call_sha256_16']))
            except G7221ExternalError as error:
                decoded_check.update(match=False, error=str(error))
        else:
            decoded_check.update(match=None, reason='encoder differs: SDK packets beyond the first are not stored')
        report['decoder_of_encoded'].append(decoded_check)
        first = {'name': entry['name']}
        try:
            with G7221ExternalDecoder(executable, arguments=arguments, timeout=timeout) as decoder:
                pcm_out = decoder.decode_call(bytes.fromhex(entry['first_packet_hex']))
            first['match'] = short(pcm_out) == entry['decoded_call_sha256_16'][0]
        except G7221ExternalError as error:
            first.update(match=False, error=str(error))
        report['decoder_first_packet'].append(first)
    dcases = {case['name']: case for case in G7221_DECODER_CASES}
    for entry in fixture['decoder']:
        case = dcases[entry['name']]
        data = vector_decoder_input(dict(case, frames=case['calls']), 80)
        result = {'name': entry['name'], 'calls': entry['calls']}
        try:
            with G7221ExternalDecoder(executable, arguments=arguments, timeout=timeout) as decoder:
                decoded = [decoder.decode_call(data[i * 80:(i + 1) * 80]) for i in range(entry['calls'])]
            result.update(match=hashlib.sha256(b''.join(decoded)).hexdigest() == entry['decoded_sha256'],
                          first_mismatching_call=first_mismatch([short(d) for d in decoded],
                                                                entry['decoded_call_sha256_16']))
        except G7221ExternalError as error:
            result.update(match=False, error=str(error))
        report['decoder'].append(result)
    checks = report['encoder'] + report['decoder_first_packet'] + report['decoder'] + \
        [item for item in report['decoder_of_encoded'] if item['match'] is not None]
    report['matched'] = sum(1 for item in checks if item['match'])
    report['checked'] = len(checks)
    report['bit_exact'] = bool(checks) and report['matched'] == len(checks) and \
        all(item['match'] is not None for item in report['decoder_of_encoded'])
    return report
