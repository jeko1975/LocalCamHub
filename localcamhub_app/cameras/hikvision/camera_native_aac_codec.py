# Copyright (c) 2026 LocalCamHub contributors
# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Finite in-memory AAC-LC clip codec using the supplied local FFmpeg executable.

No audio hardware, URL, camera, file output or SDK is accessed. This is not a
persistent real-time encoder: independent clips contain AAC priming/padding.
No gapless timing or microphone/speaker integration is claimed. Input and
accepted output sizes are bounded; subprocess.run captures stdout until exit.
Stderr is discarded, while a nonzero process exit still raises an error. Frame
counts/timeouts limit trusted FFmpeg work, not its peak process RAM or stdout
capture. -max_alloc limits one FFmpeg allocation, not total memory.
"""
from dataclasses import dataclass, field
from pathlib import Path
import subprocess
from localcamhub_app.cameras.hikvision.camera_native_aac import AACError, MAX_CHUNK_BYTES, frame_info, split_adts

MAX_PCM_SAMPLES = 32000
MAX_DECODE_FRAMES = 64


@dataclass(frozen=True)
class EncodedClip:
    frames: tuple = field(repr=False)
    input_samples: int
    sample_rate_hz: int = 16000
    channels: int = 1
    gapless_timing_available: bool = False


class FFmpegAAC:
    """Bounded AAC-LC/16k/mono/32kbps conversion, with no device integration."""
    def __init__(self, executable):
        path = Path(executable)
        if not path.is_absolute() or not path.is_file():
            raise AACError('A local absolute FFmpeg executable is required.')
        self.executable = path

    def _run(self, arguments, data, output_limit):
        command = [str(self.executable), '-nostdin', '-hide_banner', '-loglevel',
                   'error', '-xerror', '-max_alloc', '16777216',
                   '-protocol_whitelist', 'pipe'] + arguments
        try:
            result = subprocess.run(command, input=data, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=10,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except (OSError, subprocess.TimeoutExpired):
            raise AACError('Local AAC codec execution failed or timed out.') from None
        if result.returncode or not result.stdout or len(result.stdout) > output_limit:
            raise AACError('Local AAC codec did not return a valid bounded result.')
        return result.stdout

    def encode_clip(self, pcm):
        if not isinstance(pcm, (bytes, bytearray)) or not 2 <= len(pcm) <= MAX_PCM_SAMPLES * 2 or len(pcm) % 2:
            raise AACError('AAC clip requires bounded complete PCM16 samples.')
        raw = self._run(['-f', 's16le', '-ar', '16000', '-ac', '1', '-i', 'pipe:0',
            '-map', '0:a:0', '-c:a', 'aac', '-profile:a', 'aac_low', '-b:a', '32000',
            '-threads', '1', '-frames:a', '34', '-f', 'adts', 'pipe:1'],
            bytes(pcm), MAX_CHUNK_BYTES)
        frames = split_adts(raw)
        if len(frames) > 34:
            raise AACError('AAC encoded frame count exceeds the clip bound.')
        return EncodedClip(frames=frames, input_samples=len(pcm) // 2)

    def decode_clip(self, frames):
        if not isinstance(frames, (tuple, list)) or not 1 <= len(frames) <= MAX_DECODE_FRAMES:
            raise AACError('AAC decode requires a bounded frame sequence.')
        total = 0
        checked = []
        for frame in frames:
            frame_info(frame)
            total += len(frame)
            if total > MAX_CHUNK_BYTES:
                raise AACError('AAC clip exceeds the encoded input bound.')
            checked.append(bytes(frame))
        pcm = self._run(['-f', 'aac', '-i', 'pipe:0', '-map', '0:a:0',
            '-c:a', 'pcm_s16le', '-ar', '16000', '-ac', '1', '-threads', '1',
            '-frames:a', str(len(checked)), '-f', 's16le', 'pipe:1'],
            b''.join(checked), len(checked) * 1024 * 2)
        if len(pcm) != len(checked) * 1024 * 2:
            raise AACError('AAC decode did not return every complete 1024-sample frame.')
        return pcm
