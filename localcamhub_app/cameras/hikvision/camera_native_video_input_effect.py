# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET1286 image-input configuration reader; no writes or activation.

The 248-byte wire profile was compared to the locally pinned SDK DLL using a
synthetic peer. This implements that strict profile, not the entire SDK API.
Callers own authorization, deadlines and authenticated session lifecycle.
"""
import struct

SDK_GET = 1286
WIRE_GET = 0x111166
REQUEST_FAMILY = 0x63000002
SIZE = 248
EFFECT_OFFSET = 152
EFFECT_NAMES = ('brightness', 'contrast', 'saturation', 'hue', 'sharpness', 'denoising')
MODE_NAMES = {0: 'standard', 1: 'indoor', 2: 'dim_light', 3: 'outdoor', 255: 'custom'}


class VideoInputEffectError(ValueError):
    """Data falls outside the evidenced strict read profile."""


def sdk_view(raw):
    """Return the entire little-endian SDK ABI for one strict wire response.

    Size, mode and six DWORD values change byte order; the observed DLL zeros
    all 218 reserved bytes. Unknown numeric values remain unchanged. Original
    wire bytes are never altered or made available as a write template.
    """
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != SIZE:
        raise VideoInputEffectError('Unverified image-input response length.')
    if struct.unpack_from('!I', raw)[0] != SIZE:
        raise VideoInputEffectError('Unverified image-input structure size.')
    result = bytearray(SIZE)
    struct.pack_into('<IH', result, 0, SIZE, struct.unpack_from('!H', raw, 4)[0])
    struct.pack_into('<6I', result, EFFECT_OFFSET, *struct.unpack_from('!6I', raw, EFFECT_OFFSET))
    return bytes(result)


def decode(raw):
    data = sdk_view(raw)
    mode = struct.unpack_from('<H', data, 4)[0]
    values = struct.unpack_from('<6I', data, EFFECT_OFFSET)
    return {
        'contract': 'private_GET1286_strict_248_byte_profile',
        'mode_code': mode, 'mode': MODE_NAMES.get(mode), 'mode_known': mode in MODE_NAMES,
        'effect_values': dict(zip(EFFECT_NAMES, values)),
        'documented_range_valid': dict(zip(EFFECT_NAMES, (value <= 255 for value in values))),
        'effect_values_apply_to_custom_mode': mode == 255,
        'effective_picture_values_verified': False,
        'SDK_zeroed_reserved_bytes': 218, 'GET_normalization_only': True,
        'hardware_availability_verified': False,
    }


class VideoInputEffectReader:
    """One GET for a video channel in the candidate's policy range 1..64."""
    def __init__(self, device):
        self.device = device

    def read(self, channel):
        if type(channel) is not int or not 1 <= channel <= 64:
            raise VideoInputEffectError('Invalid image-input video channel.')
        tail = struct.pack('!I', channel)
        packet = self.device.command(WIRE_GET, tail)
        if (not isinstance(packet, bytes) or len(packet) != 36
                or struct.unpack_from('!I', packet)[0] != 36
                or struct.unpack_from('!I', packet, 12)[0] != WIRE_GET
                or packet[32:] != tail):
            raise VideoInputEffectError('Unverified image-input request shape.')
        # Preserve authenticated/session data. SDK observations place a channel
        # WORD at offset30 as well as the DWORD tail. Bytes24..29 are client
        # metadata supplied by the session, not constants from a capture.
        packet = (packet[:4] + struct.pack('!I', REQUEST_FAMILY) + packet[8:30]
                  + struct.pack('!H', channel) + packet[32:])
        with self.device.wire() as wire:
            wire.send(packet)
            payload_word, status, returned, data = wire.frame()
        # Reply word2 varies with payload. Stricter than the DLL's acceptance
        # of nonzero word4: only the evidenced normal success shape is exposed.
        if status != 1 or returned != 0:
            raise VideoInputEffectError('Image-input GET not confirmed.')
        return decode(data)
