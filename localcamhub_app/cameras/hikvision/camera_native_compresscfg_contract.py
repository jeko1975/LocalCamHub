# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pure observed SDK1041 completion subset, not a stream/hardware setter."""
import struct
from localcamhub_app.cameras.hikvision.camera_native_compresscfg_set import PhysicalWriteBlocked
SCOPE='pinned_SDK6.1.9.4_SET1041_owned_loopback_observations'
class UnobservedCompletion(ValueError):pass

def _out(ok,error,origin,complete):
    return {'observed_SDK_bool':ok,'observed_SDK_error_if_false':error,
      'origin':origin,'complete_reply':complete,'scope':SCOPE,
      'physical_application_verified':False,'full_SDK_contract_verified':False}

def normalize_completion(frame,completion='frame'):
    """Use actual received bytes/typed EOF. The second DWORD is opaque.

    No SDK timeout was established: configured1000ms and a peer2s hold followed
    by EOF produced SDK9. A typed timeout has no SDK mapping in this subset.
    """
    if type(frame) is not bytes or type(completion) is not str:
        raise UnobservedCompletion('Exact bytes and completion label required.')
    if completion=='eof' and frame==b'':
        return _out(False,9,'no_ACK_EOF_observed_after_peer_2s_hold',False)
    if completion=='eof' and len(frame)==20:
        size,opaque,status,returned=struct.unpack('!4I',frame[:16])
        if (size,status,returned)==(24,1,0):return _out(False,9,'truncated_ACK_EOF',False)
    if completion!='frame' or len(frame)<16:
        raise UnobservedCompletion('Unobserved completion; no SDK error mapping.')
    size,opaque,status,returned=struct.unpack('!4I',frame[:16])
    if size!=len(frame):raise UnobservedCompletion('Incomplete ACK.')
    shape=(status,returned,len(frame)-16)
    if shape in ((1,0,0),(1,99,1)):return _out(True,None,None,True)
    if shape==(0,0,0):return _out(False,9,'complete_frame_status0',True)
    if shape==(2,0,0):return _out(False,2,'complete_frame_status2',True)
    raise UnobservedCompletion('Unobserved status/returned/payload profile.')

def apply(*args,**kwargs):
    raise PhysicalWriteBlocked('Physical compression SET is blocked.')
