# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Shared errors and helpers of the camera_native_fn_* candidates (no I/O, no vendor SDK).

Kept separate from the maintenance candidate so that the isolation rules of each private
candidate stay independent. ``apply_segments`` uses the same segment format as the
maintenance layouts: (start, length, kind, origin, step) with kind 'w' (copy, step +-1),
'c' (constant), 'v4' (four bytes as dotted IPv4 text), 'v6' (sixteen bytes as IPv6 text) and
'f1000' (BE32 at ``origin`` -> LE float32 of value / 1000).
"""
import ipaddress
import struct

from localcamhub_app.cameras.sd_recordings import RecordingError


class FunctionError(RecordingError):
    """``outcome`` says what reached the device: not_sent, uncertain, acknowledged."""
    def __init__(self, message, *, outcome='not_sent', sdk_error=None):
        super().__init__(message)
        self.outcome = outcome
        self.sdk_error = sdk_error


class NotMeasured(FunctionError):
    """The wire form needed is not measured: refused before the data is sent."""


class OptInRequired(PermissionError):
    """The private opt-in keyword was not exactly True."""


def require(flag, keyword):
    if flag is not True:
        raise OptInRequired('Operazione protetta: serve %s=True esplicito.' % keyword)


def float_thousandths(value):
    """LE float32 of (float)value / 1000.0f (float32 arithmetic; the double quotient of two
    float32 operands rounds to the same float32)."""
    single = struct.unpack('<f', struct.pack('<f', float(value)))[0]
    return struct.pack('<f', single / 1000.0)


def apply_segments(segments, source, size):
    out = bytearray(size)
    for start, length, kind, origin, step in segments:
        if kind == 'c':
            out[start:start + length] = bytes((origin,)) * length
        elif kind == 'v4':
            text = '.'.join(str(source[origin + step * k]) for k in range(4)).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'v6':
            text = str(ipaddress.IPv6Address(bytes(source[origin:origin + 16]))).encode('ascii')
            out[start:start + length] = text.ljust(length, b'\0')[:length]
        elif kind == 'f1000':
            out[start:start + 4] = float_thousandths(struct.unpack_from('!I', source, origin)[0])
        else:
            out[start:start + length] = bytes(source[origin + step * k] for k in range(length))
    return bytes(out)
