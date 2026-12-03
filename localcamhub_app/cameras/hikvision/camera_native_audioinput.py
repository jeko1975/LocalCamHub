# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private bounded GET3201 microphone/line configuration reader.

Configured input values only. No audio session, microphone samples, sound output,
SET operation, revision cache or production activation is provided.
"""
import struct

SDK_GET = 3201
WIRE_GET = 0x113201
REQUEST_FAMILY = 0x63000002
SIZE = 8

class AudioInputError(ValueError):
    """Reply or request falls outside the locally evidenced read profile."""

def sdk_view(raw):
    """Normalize the strict eight-byte subset to the local SDK GET result.

    The three BYTE codes are unchanged, including undocumented values. The five
    reserved output bytes are zeroed by the observed DLL, not mapped for SET.
    Original input remains untouched. Malformed lengths are rejected even where
    the local SDK accepted them; no full API or C ABI parity is claimed.
    """
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != SIZE:
        raise AudioInputError('Unverified audio-input response size.')
    return bytes(raw[:3]) + bytes(5)

def decode(raw):
    data = sdk_view(raw)
    kind, volume, noise = data[:3]
    return {'contract': 'private_GET3201_strict_8_byte_subset',
        'input_type_code': kind, 'input_type': {0:'microphone',1:'line'}.get(kind),
        'input_type_known': kind in (0,1), 'volume_code': volume,
        'documented_volume_range_valid': volume <= 100,
        'configured_volume_percent': volume if volume <= 100 else None,
        'noise_filter_code': noise, 'noise_filter_enabled': bool(noise) if noise in (0,1) else None,
        'noise_filter_known': noise in (0,1), 'SDK_zeroed_reserved_bytes':5,
        'reserved_semantics_unmapped':True,'GET_normalization_only':True,
        'hardware_availability_verified':False,'microphone_capture_verified':False}

class AudioInputReader:
    """One authenticated GET; caller owns authorization, deadline and session.

    Channels follow existing candidate policy1..64. This is a policy bound,
    not a claim that every installed camera supports every such channel.
    """
    def __init__(self, device):
        self.device = device

    def read(self, channel):
        if type(channel) is not int or not 1 <= channel <= 64:
            raise AudioInputError('Invalid audio-input video channel.')
        packet = self.device.command(WIRE_GET, struct.pack('!I', channel))
        if not isinstance(packet,bytes) or len(packet) != 36:
            raise AudioInputError('Unverified audio-input request shape.')
        # Session.command builds the authenticated32-byte header. This reader
        # overrides only the request-family word, as the SDK oracle emitted.
        packet = packet[:4] + struct.pack('!I', REQUEST_FAMILY) + packet[8:]
        with self.device.wire() as wire:
            wire.send(packet)
            family, status, returned, data = wire.frame()
        # The payload-dependent second word is deliberately not a constant.
        if status != 1 or returned != 0:
            raise AudioInputError('Audio-input GET not confirmed.')
        return decode(data)
