# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""SET1003 R1 strict measured completion bytes; no physical application. Original freeze unchanged."""
import struct
from localcamhub_app.cameras.hikvision.camera_native_piccfg_set import PhysicalWriteBlocked, verification_scope

class UnobservedCompletion(ValueError):
    """The measured SDK cases do not classify this completion."""

def normalize_completion(frame, completion='frame'):
    if type(frame) is not bytes or completion not in ('frame', 'eof') or len(frame) < 16:
        raise UnobservedCompletion('Unobserved picture completion.')
    size, opaque, status, returned = struct.unpack_from('!4I', frame)
    result = verification_scope()
    if completion == 'eof' and (size, len(frame), status, returned) == (24, 20, 1, 0) and frame[16:] == bytes(4):
        ok, error, origin, complete = False, 9, 'observed_truncated_ACK_EOF', False
    elif completion == 'frame' and size == len(frame):
        shape = (status, returned, len(frame)-16)
        if shape == (1, 0, 0) or (shape == (1, 99, 1) and frame[16:] == b'\x7f'):
            ok, error, origin, complete = True, None, 'observed_positive_ACK', True
        elif shape == (0, 0, 0):
            ok, error, origin, complete = False, 9, 'observed_complete_status0_ACK', True
        elif shape == (2, 0, 0):
            ok, error, origin, complete = False, 2, 'observed_complete_status2_ACK', True
        else:
            raise UnobservedCompletion('Unobserved picture ACK shape.')
    else:
        raise UnobservedCompletion('Unobserved picture frame length.')
    result.update(observed_SDK_bool=ok, observed_SDK_error_if_false=error,
                  origin=origin, complete_reply=complete, second_word_opaque=True)
    return result

def apply(*args, **kwargs):
    raise PhysicalWriteBlocked('Physical image configuration writes are blocked.')
