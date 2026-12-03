# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure SET1005 completion classifier; no transport, SDK load or hardware access.

NOT COMPARED WITH THE SDK FOR SET1005. No original-SDK fixture exists yet for
this command. The accepted forms are the ACK shapes measured on the other
private SET subsets of the same request family (SET1003, SET1041, SET1068):
a complete 16-byte status1/returned0 frame and the exact 17-byte
status1/returned99/0x7F frame. Complete status0/status2 frames are classified
as camera rejections by analogy only. Every other form, including EOF, partial
frames and timeouts, is an uncertain outcome: the SET may or may not have been
applied and the caller must re-read before any further attempt.
The second DWORD stays opaque, as in the measured subsets.
"""
import struct

SDK_SET = 1005
WIRE_SET = 0x110021
SCOPE = 'SET1005_ACK_forms_by_analogy_with_measured_SET1003_SET1041_SET1068'
SDK_COMPARED = False
MAX_ACK_BYTES = 1024


class UnobservedCompletion(ValueError):
    """No outcome (and no SDK error) is assigned to this completion form."""


def _out(ok, error, origin):
    return {'accepted': ok, 'analogous_SDK_error_if_false': error, 'origin': origin,
            'complete_reply': True, 'scope': SCOPE, 'SDK_compared_for_SET1005': SDK_COMPARED,
            'physical_application_verified': False, 'full_SDK_contract_verified': False}


def normalize_completion(frame, completion='frame'):
    """Classify the exact received bytes of one ACK.

    ``completion`` must be 'frame' (a whole frame was read). Anything else, or a
    frame outside the four shapes below, raises UnobservedCompletion.
    """
    if type(frame) is not bytes or completion != 'frame':
        raise UnobservedCompletion('Completion form not measured: outcome uncertain.')
    if not 16 <= len(frame) <= MAX_ACK_BYTES:
        raise UnobservedCompletion('Incomplete or oversized ACK: outcome uncertain.')
    size, _opaque, status, returned = struct.unpack_from('!4I', frame)
    if size != len(frame):
        raise UnobservedCompletion('ACK size word mismatch: outcome uncertain.')
    payload = frame[16:]
    if (status, returned, payload) == (1, 0, b''):
        return _out(True, None, 'positive_ACK_form_measured_on_other_SETs')
    if (status, returned, payload) == (1, 99, b'\x7f'):
        return _out(True, None, 'positive_payload_ACK_form_measured_on_other_SETs')
    if (status, returned, payload) == (0, 0, b''):
        return _out(False, 9, 'status0_negative_ACK_by_analogy')
    if (status, returned, payload) == (2, 0, b''):
        return _out(False, 2, 'status2_negative_ACK_by_analogy')
    raise UnobservedCompletion('Unmeasured status/returned/payload: outcome uncertain.')
