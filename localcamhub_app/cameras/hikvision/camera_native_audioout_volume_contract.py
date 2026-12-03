# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Offline completion normalization for the measured SET3238 synthetic profiles."""
import struct
from localcamhub_app.cameras.hikvision.camera_native_audioout_volume_set import PhysicalWriteBlocked

SCOPE='SDK6.1.9.4_SET3238_loopback_receive_timeout1000ms'

class UnobservedCompletion(ValueError):
    """No SDK error mapping is asserted for this unmeasured combination."""

def _result(success,error,origin,complete):
    return {'scope':SCOPE,'observed_SDK_bool':success,'observed_SDK_error_if_false':error,
      'completion_origin':origin,'complete_reply':complete,
      'positive_ACK_observed':bool(success and complete),
      'physical_application_verified':False,'full_SDK_contract_verified':False}

def normalize_completion(frame,completion='frame'):
    """Use actual received bytes and typed completion only, never profile names.

    Word2 is opaque. SDK9 is a receive error observed with complete status0,
    truncated response+EOF and missing response+EOF; it alone is not evidence
    of a camera rejection. Timeout10 is limited to the measured1000ms context.
    """
    if type(frame) is not bytes or type(completion) is not str:
        raise UnobservedCompletion('Owned bytes and typed completion required.')
    if frame==b'' and completion=='timeout':
        return _result(False,10,'no_ACK_timeout',False)
    if frame==b'' and completion=='eof':
        return _result(False,9,'no_ACK_eof_receive_error',False)
    if completion=='eof' and len(frame)==20:
        size,opaque,status,returned=struct.unpack('!4I',frame[:16])
        if (size,status,returned)==(24,1,0):
            return _result(False,9,'truncated_ACK_eof_receive_error',False)
    if completion!='frame' or len(frame)<16:
        raise UnobservedCompletion('Unobserved completion shape.')
    size,opaque,status,returned=struct.unpack('!4I',frame[:16])
    if size!=len(frame):raise UnobservedCompletion('Frame incomplete.')
    profile=(status,returned,len(frame)-16)
    if profile in ((1,0,0),(1,99,1)):
        return _result(True,None,'complete_observed_positive',True)
    if profile==(0,0,0):
        return _result(False,9,'complete_observed_status0_receive_error',True)
    if profile==(2,0,0):
        return _result(False,2,'complete_observed_status2',True)
    raise UnobservedCompletion('Unobserved status/returned/payload profile.')

def apply(*args,**kwargs):
    raise PhysicalWriteBlocked('Physical speaker SET is blocked.')
