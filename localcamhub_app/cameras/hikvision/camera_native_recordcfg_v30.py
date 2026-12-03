# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET1004 read-contract extension; no schedule writes or SDK load.

Existing native Settings owns command/status/returned validation and its UI view.
This read-only adapter adds strictly evidenced normalization for unexposed fields
and reserved-byte clearing. It never changes the existing preserved-wire SET path.
"""
import struct
from localcamhub_app.cameras.hikvision import camera_native_settings as existing

SDK_GET=1004
WIRE_GET=0x110020
SIZE=508
POST_SECONDS={0:5,1:10,2:30,3:60,4:120,5:300,6:600}
PRE_SECONDS={0:0,1:5,2:10,3:15,4:20,5:25,6:30}
STREAMS={0:'main',1:'sub',2:'main_and_sub',3:'third'}

class RecordConfigError(ValueError):
    """The requested strict recording configuration profile is unverified."""

def sdk_view(raw):
    """Reuse the integrated UI codec, then normalize the evidenced GET-only ABI.

    SDK clears seven all-day reserved bytes, three bytes per schedule slot and
    the final reserved byte. The original wire data is not modified or retained.
    """
    if not isinstance(raw,(bytes,bytearray)) or len(raw)!=SIZE:
        raise RecordConfigError('Unverified recording response size.')
    if struct.unpack_from('!I',raw)[0]!=SIZE:
        raise RecordConfigError('Unverified recording structure version.')
    out=bytearray(existing.view('recording',raw))
    struct.pack_into('<I',out,492,struct.unpack_from('!I',raw,492)[0])
    struct.pack_into('<H',out,500,struct.unpack_from('!H',raw,500)[0])
    for day in range(7):
        out[11+day*4]=0
        if out[10+day*4]==9:out[10+day*4]=6
    for slot in range(56):
        out[41+slot*8:44+slot*8]=bytes(3)
        if out[40+slot*8]==9:out[40+slot*8]=6
    out[507]=0
    return bytes(out)

def _bool(code):return bool(code) if code in (0,1) else None

def decode(raw):
    """Return documented non-identity fields without inventing device support.

    Device auto-delete duration is unrelated to the server's archive-retention
    policy. A configured schedule/record flag is not proof that media exists,
    is continuously recorded or contains every source frame.
    """
    abi=sdk_view(raw);days=[]
    for day in range(7):
        base=8+day*4;all_day=struct.unpack_from('<H',abi,base)[0]
        slots=[]
        for slot in range(8):
            base=36+(day*8+slot)*8;sh,sm,eh,em,kind=abi[base:base+5]
            clocks=sh<24 and sm<60 and ((eh<24 and em<60) or (eh==24 and em==0))
            slots.append({'slot_index':slot,'start_hour':sh,'start_minute':sm,'end_hour':eh,'end_minute':em,'record_type_code':kind,'record_type_wire_code':raw[base+4],'clock_values_valid':clocks})
        days.append({'day_index':day,'all_day_code':all_day,'all_day_enabled':_bool(all_day),'all_day_record_type_code':abi[10+day*4],'all_day_record_type_wire_code':raw[10+day*4],'slots':slots})
    enabled,post,pre,duration=struct.unpack_from('<I',abi,4)[0],struct.unpack_from('<I',abi,484)[0],struct.unpack_from('<I',abi,488)[0],struct.unpack_from('<I',abi,492)[0]
    lock=struct.unpack_from('<H',abi,500)[0]
    return {'contract':'private_GET1004_strict_508_byte_subset','record_enabled_code':enabled,'record_enabled':_bool(enabled),
        'days':days,'post_record_code':post,'post_record_seconds':POST_SECONDS.get(post),
        'pre_record_code':pre,'pre_record_seconds':PRE_SECONDS.get(pre),'pre_record_as_much_as_possible':pre==7,
        'device_auto_delete_days_code':duration,'device_auto_delete_days':duration if duration!=0xffffffff else None,
        'device_auto_delete_setting_supported':duration!=0xffffffff,
        'redundancy_record_code':abi[496],'redundancy_record_enabled':_bool(abi[496]),
        'audio_record_code':abi[497],'audio_record_enabled':_bool(abi[497]),
        'stream_type_code':abi[498],'stream_type':STREAMS.get(abi[498]),'passback_code':abi[499],
        'lock_duration_hours_code':lock,'lock_duration_hours':lock if lock!=0xffff else None,'permanent_lock':lock==0xffff,
        'record_backup_code':abi[502],'svc_frame_reduction_code':abi[503],
        'record_manage_code':abi[504],'scheduled_recording_management_enabled':abi[504]==0 if abi[504] in (0,1) else None,
        'extra_save_audio_code':abi[505],'intelligent_record_header_code':abi[506],
        'header_public_doc_trailing_byte_discrepancy':True,'reserved_bytes_sdk_zeroed':176,
        'hardware_availability_verified':False,'media_existence_or_completeness_verified':False}

class RecordConfigReader:
    """One caller-authorized GET; native Session owns deadline and cancellation."""
    def __init__(self,device):self.device=device
    def read(self,channel):
        existing.group_channel('recording',channel)
        # Reuse integrated read-only transport guards; no cached SET revision.
        raw=existing.Settings(self.device).read(WIRE_GET,struct.pack('!I',channel))
        return decode(raw)
