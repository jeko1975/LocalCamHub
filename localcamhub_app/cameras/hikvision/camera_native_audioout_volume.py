# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET3237 full-read profile; reuse existing native Settings transport.

The integrated speaker UI codec already reads volume correctly. This separate
read-only view adds the independently observed SDK version/reserved behavior.
Never use its zeroed reserved bytes as a settings write payload.
"""
import struct
from localcamhub_app.cameras.hikvision import camera_native_settings as existing

SDK_GET=3237
WIRE_GET=0x113026
SIZE=68

class AudioOutVolumeError(ValueError):
    """Response falls outside the locally verified GET3237 profile."""

def sdk_view(raw):
    """Normalize exactly the evidenced 68-byte SDK GET output.

    The wire starts with a network-order WORD size, followed by two opaque
    header bytes. SDK overwrites all four with little-endian DWORD68, copies
    only volume byte4, and clears63 reserved output bytes. Original raw bytes
    remain untouched. No SDK-compatible error-number mapping is claimed.
    """
    if not isinstance(raw,(bytes,bytearray)) or len(raw)!=SIZE:
        raise AudioOutVolumeError('Unverified audio-output response size.')
    if struct.unpack_from('!H',raw)[0]!=SIZE:
        raise AudioOutVolumeError('Unverified audio-output structure version.')
    result=bytearray(existing.view('speaker',raw))
    result[5:]=bytes(63)
    return bytes(result)

def decode(raw):
    """Return codes and validity only; no reserved data or identity fields.

    SDK preserves byte values101..255, although the header documents0..100.
    Retain the code and mark it invalid instead of clamping or inventing units.
    The percentage is a configured code, not measured acoustic output.
    """
    abi=sdk_view(raw)
    volume=abi[4]
    return {'contract':'private_GET3237_strict_68_byte_subset',
        'volume_code':volume,'documented_range_valid':volume<=100,
        'configured_volume_percent':volume if volume<=100 else None,
        'wire_size_WORD':SIZE,'SDK_size_DWORD':SIZE,
        'SDK_zeroed_reserved_bytes':63,'opaque_header_bytes_not_exposed':2,
        'reserved_semantics_unmapped':True,'GET_normalization_only':True,
        'hardware_availability_verified':False,'sound_emission_verified':False}

class AudioOutVolumeReader:
    """One channel GET, no write entry point and no settings revision cache.

    Authorization and deadline remain the caller session's responsibility.
    Channel is bounded to the existing Settings1..64 policy; the SDK itself
    serializes other signed channel values without proving hardware validity.
    """
    def __init__(self,device):self.device=device
    def read(self,channel):
        existing.group_channel('speaker',channel)
        raw=existing.Settings(self.device).read(WIRE_GET,struct.pack('!I',channel))
        return decode(raw)
