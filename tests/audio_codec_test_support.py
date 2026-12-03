# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Deterministic synthetic PCM16 vectors shared by the audio codec tests and
tools/audio_sdk_capture.py. Pure Python, no SDK, no audio device, no camera."""
import hashlib


# The generators live in the runtime module (its owner self-test needs them without
# this test-only file); re-exported here under their historical names.
from localcamhub_app.cameras.hikvision.camera_native_g7221_external import (  # noqa: E402
    G7221_DECODER_CASES, G7221_ENCODER_CASES, _xorshift, vector_code_bytes as code_bytes,
    vector_decoder_input as decoder_input, vector_pcm as pcm, vector_samples as samples)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


G726_ENCODER_CASES = [
    {'name': 'silence', 'spec': {'kind': 'silence'}, 'frames': 4, 'resets': [0]},
    {'name': 'sine440', 'spec': {'kind': 'sine', 'freq': 440, 'amp': 8000}, 'frames': 6, 'resets': [0]},
    {'name': 'sweep', 'spec': {'kind': 'sweep', 'f0': 100, 'f1': 3800, 'amp': 12000}, 'frames': 10, 'resets': [0]},
    {'name': 'noise', 'spec': {'kind': 'noise', 'seed': 12345}, 'frames': 6, 'resets': [0, 3]},
    {'name': 'noise_quiet', 'spec': {'kind': 'noise', 'seed': 777, 'shift': 6}, 'frames': 6, 'resets': [0]},
    {'name': 'full_scale', 'spec': {'kind': 'square', 'period': 10}, 'frames': 6, 'resets': [0, 4]},
    {'name': 'ramp', 'spec': {'kind': 'ramp', 'step': 997}, 'frames': 4, 'resets': [0]},
]

G726_DECODER_CASES = [
    {'name': 'random', 'seed': 99, 'frames': 8, 'resets': [0, 5]},
    {'name': 'random2', 'seed': 4242, 'frames': 6, 'resets': [0]},
    {'name': 'zeros', 'fill': 0, 'frames': 3, 'resets': [0]},
    {'name': 'ones', 'fill': 255, 'frames': 3, 'resets': [0]},
]

G722_ENCODER_CASES = [
    {'name': 'silence', 'spec': {'kind': 'silence', 'rate': 16000}, 'frames': 3},
    {'name': 'sine1k', 'spec': {'kind': 'sine', 'freq': 1000, 'amp': 10000, 'rate': 16000}, 'frames': 4},
    {'name': 'noise', 'spec': {'kind': 'noise', 'seed': 31337, 'rate': 16000}, 'frames': 4},
]


