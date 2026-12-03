# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure normalization of the observed synthetic SET1068 completion subset.

No transport, authentication or hardware application is supplied. The caller
owns provenance of frame/completion. The peer's hold2s context is historical
fixture provenance, not timing measured by this function. No SDK10 timeout
profile was observed. The second DWORD stays opaque.
"""
import struct
from localcamhub_app.cameras.hikvision.camera_native_ccdparamcfg_set import PhysicalWriteBlocked


class UnobservedCompletion(ValueError):
    """No SDK outcome is assigned to unmeasured forms."""


def _out(ok, error, origin, complete):
    return {'observed_SDK_bool': ok, 'observed_SDK_error_if_false': error,
            'origin': origin, 'complete_reply': complete,
            'physical_application_verified': False, 'full_SDK_contract_verified': False}


def normalize_completion(frame, completion='frame'):
    if not isinstance(frame, bytes):
        raise UnobservedCompletion('Unobserved frame carrier.')
    if frame == b'' and completion == 'eof_after_peer_hold2s':
        return _out(False, 9, 'no_ACK_EOF_observed_after_peer_2s_hold', False)
    if completion == 'eof' and len(frame) == 20:
        size, opaque, status, returned = struct.unpack_from('!4I', frame)
        if (size, status, returned, frame[16:]) == (24, 1, 0, bytes(4)):
            return _out(False, 9, 'truncated_ACK_EOF_observed', False)
    if completion == 'frame' and len(frame) >= 16:
        size, opaque, status, returned = struct.unpack_from('!4I', frame)
        if size == len(frame):
            if (size, status, returned) == (16, 1, 0):
                return _out(True, None, 'complete_positive_ACK_observed', True)
            if (size, status, returned, frame[16:]) == (17, 1, 99, b'\x7f'):
                return _out(True, None, 'complete_positive_payload_ACK_observed', True)
            if (size, status, returned) == (16, 0, 0):
                return _out(False, 9, 'complete_ACK_status0_observed_SDK9', True)
            if (size, status, returned) == (16, 2, 0):
                return _out(False, 2, 'complete_ACK_status2_observed_SDK2', True)
    raise UnobservedCompletion('Unobserved completion form; no inferred SDK error.')


def apply(*args, **kwargs):
    raise PhysicalWriteBlocked('Physical SET1068 is unavailable.')
