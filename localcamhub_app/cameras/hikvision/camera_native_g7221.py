# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Framing of the HCNetSDK "G722" audio codec (a G.722.1-class 16 kbit/s codec).

No camera, socket, audio device or SDK access. This module does NOT encode or
decode audio: no G.722.1 encoder/decoder exists in LocalCamHub; an optional
owner-installed external program can be driven through
camera_native_g7221_external (see docs/integration/audio.md). It only holds what
was measured black-box on HCNetSDK V6.1.9.4 x64 (test_g7221_sdk_fixtures.json,
written by tools/g7221_sdk_capture.py):

* one SDK call is 640 samples of 16 kHz signed little-endian PCM16 (1280 bytes,
  40 ms) <-> 80 bytes = two consecutive 20 ms frames of one uniform frame codec,
  320 samples / 320 bits / 40 bytes each (16 kbit/s). Delaying the input by 320
  samples delays the output by exactly one 40-byte frame; the encoder of frame k
  reads input samples [320*(k-1), 320*(k+1)) (50 % overlapped 640-sample window);
  the end-to-end delay is 320 samples;
* within a 40-byte frame the bits are stored as twenty 16-bit words, each word
  little-endian. Reading every word most-significant bit first, the bits whose
  inversion does not change the decoder output (unused bits, which the SDK
  encoder sets to 1) form the tail of the frame; in plain byte order they do not. ITU-T G.722.1 Annex A
  transmits the bit stream as octets in that same first-to-last bit order, so
  ``sdk_frame_to_transmission_order`` swaps the two bytes of every word. This is
  an inference from decoder bit sensitivity, consistent with the Recommendation
  text (unused bits at the end are set to one, clause 3.6; the frame starts with
  the 5-bit rms_index(0), MSB first, clause 3.3: read this way the silence frame
  starts with 1, the smallest allowed value), not a check against a G.722.1
  reference implementation.
"""
from localcamhub_app.cameras.hikvision.camera_native_audio import AudioCodecError, _data

SAMPLE_RATE_HZ = 16000
FRAME_SAMPLES = 320
FRAME_BITS = 320
FRAME_BYTES = FRAME_BITS // 8
FRAMES_PER_SDK_CALL = 2
SDK_PCM_BYTES = FRAMES_PER_SDK_CALL * FRAME_SAMPLES * 2
SDK_PACKET_BYTES = FRAMES_PER_SDK_CALL * FRAME_BYTES
CODEC_DELAY_SAMPLES = FRAME_SAMPLES


def _frame(frame):
    data = _data(frame)
    if len(data) != FRAME_BYTES:
        raise AudioCodecError('A G.722.1 frame at 16 kbit/s is 40 bytes.')
    return data


def split_sdk_packet(packet):
    """80-byte SDK packet -> (first 20 ms frame, second 20 ms frame) in SDK byte order."""
    data = _data(packet)
    if len(data) != SDK_PACKET_BYTES:
        raise AudioCodecError('An SDK G722 packet is 80 bytes.')
    return data[:FRAME_BYTES], data[FRAME_BYTES:]


def join_sdk_frames(first, second):
    """Two 40-byte frames (SDK byte order) -> one 80-byte SDK packet."""
    return _frame(first) + _frame(second)


def _swap_words(data):
    out = bytearray(data)
    out[0::2], out[1::2] = data[1::2], data[0::2]
    return bytes(out)


def sdk_frame_to_transmission_order(frame):
    """SDK frame (little-endian 16-bit words) -> octets in first-to-last bit order."""
    return _swap_words(_frame(frame))


def transmission_order_to_sdk_frame(frame):
    """Inverse of ``sdk_frame_to_transmission_order``."""
    return _swap_words(_frame(frame))


def frame_bits(frame):
    """The 320 bits of an SDK frame (0/1), first-transmitted bit first (inferred order)."""
    data = sdk_frame_to_transmission_order(frame)
    return [(byte >> (7 - bit)) & 1 for byte in data for bit in range(8)]
