# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Offline SET3202 completion normalization, limited to measured SDK profiles.

No stream reader, session, socket, sender or physical application is provided.
Failure codes below were actually observed with a pinned SDK synthetic peer.
Unobserved combinations fail closed without inventing a new SDK error mapping.
"""
import struct
from localcamhub_app.cameras.hikvision.camera_native_audio_input_set import PhysicalWriteBlocked

SCOPE='pinned_SDK6.1.9.4_loopback_SET3202_receive_timeout1000ms'

class UnobservedContract(ValueError):
    """Input does not match any bounded SDK completion profile established here."""

def _result(success,error,origin,complete):
    return {'scope':SCOPE,'observed_SDK_bool':success,
        'observed_SDK_error_if_false':error,'failure_origin':origin,
        'complete_reply':complete,'positive_ACK':bool(success and complete),
        'physical_application_verified':False,'full_SDK_contract_verified':False}

def normalize_completion(frame,completion='frame'):
    """Normalize an owned completion fact, never perform or infer network I/O.

    The caller labels complete-frame/EOF/timeout from a synthetic observation.
    Timeout mapping is only the measured1000ms local SDK context. The second
    DWORD stays opaque. Sizes0/1/8 and specific status/returned combinations
    below are observed subsets, not a general protocol/SDK behavior guarantee.
    """
    if type(frame) is not bytes or type(completion) is not str:
        raise UnobservedContract('Exact bytes and completion label required.')
    if completion=='timeout' and frame==b'':
        return _result(False,10,'no_ACK_timeout',False)
    if completion=='eof' and frame==b'':
        return _result(False,9,'no_ACK_eof',False)
    if completion=='eof' and len(frame)==20:
        size,opaque,status,returned=struct.unpack('!4I',frame[:16])
        if (size,status,returned)==(24,1,0):
            return _result(False,9,'truncated_ACK_eof',False)
    if completion!='frame' or len(frame)<16:
        raise UnobservedContract('Unobserved completion shape.')
    size,opaque,status,returned=struct.unpack('!4I',frame[:16])
    if size!=len(frame):
        raise UnobservedContract('Incomplete frame is not a confirmed ACK.')
    payload_size=len(frame)-16
    if (status,returned,payload_size) in ((1,0,0),(1,0,1),(1,0,8),(1,3,8),(1,99,0)):
        return _result(True,None,None,True)
    if status==0 and returned==0 and payload_size in (0,8):
        return _result(False,9,'negative_ACK_status0',True)
    if (status,returned,payload_size)==(2,0,0):
        return _result(False,2,'negative_ACK_status2',True)
    raise UnobservedContract('Unobserved status/returned/payload profile.')

def apply(*args,**kwargs):
    """Physical operations remain blocked before inspecting any supplied object."""
    raise PhysicalWriteBlocked('Physical audio-input SET is blocked.')
