# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET1002 full-read extension; never image/OSD/motion SET or SDK load.

Reuse the existing authenticated GET transport and compact motion-grid view.
Only the independently observed 1968-byte profile is normalized. Names remain
private ABI bytes and are excluded from the public decoded result.
"""
import struct
from localcamhub_app.cameras.hikvision import camera_native_settings as existing

SDK_GET=1002
WIRE_GET=0x110010
WIRE_SIZE=1968
ABI_SIZE=7752

class PictureConfigError(ValueError):
    """Input does not match the evidenced strict GET profile."""

def _swap(out,raw,source,target,fmt):
    struct.pack_into('<'+fmt,out,target,struct.unpack_from('!'+fmt,raw,source)[0])

def _bits(out,raw,source,target,count):
    for index in range(count):out[target+index]=(raw[source+index//8]>>(index%8))&1

def _handle(out,raw,source,target):
    _swap(out,raw,source,target,'I');_bits(out,raw,source+4,target+4,96)

def _lost(out,raw,source,target):
    # Compact wire carries a DWORD; SDK retains its low byte in this BYTE field.
    out[target]=raw[source+3];out[target+1:target+4]=bytes(3)
    _handle(out,raw,source+4,target+4)
    out[target+104:target+328]=raw[source+24:source+248]

def sdk_view(raw):
    """Private ABI view matching the strict SDK GET subset; never a SET input.

    Existing view owns compact64x96 motion-bit expansion and selected UI swaps.
    Preserve wire bytes separately if a caller later uses the existing SET path.
    This method contains name bytes and must never be logged or made public.
    """
    if not isinstance(raw,(bytes,bytearray)) or len(raw)!=WIRE_SIZE:
        raise PictureConfigError('Unverified picture response size.')
    if struct.unpack_from('!I',raw)[0]!=WIRE_SIZE:
        raise PictureConfigError('Unverified picture structure version.')
    out=bytearray(existing.view('osd',raw))
    _swap(out,raw,36,36,'I')
    _lost(out,raw,112,112);_lost(out,raw,360,440)
    _handle(out,raw,1380,6916)
    _bits(out,raw,1624,7240,64)
    _swap(out,raw,1640,7304,'I')
    for offset in range(0,8,2):_swap(out,raw,1644+offset,7308+offset,'H')
    _handle(out,raw,1652,7316)
    out[7416:7640]=raw[1672:1896]
    _swap(out,raw,1896,7640,'I')
    for offset in range(0,32,2):_swap(out,raw,1900+offset,7644+offset,'H')
    out[7688:7695]=raw[1944:1951]
    _swap(out,raw,1952,7696,'I')
    out[7700:7703]=raw[1956:1959]
    out[7704:7708]=raw[1960:1964]
    _swap(out,raw,1964,7708,'H');_swap(out,raw,1966,7710,'H')
    return bytes(out)

def _schedule(abi,offset):
    days=[]
    for day in range(7):
        slots=[]
        for slot in range(8):
            sh,sm,eh,em=abi[offset+(day*8+slot)*4:offset+(day*8+slot)*4+4]
            valid=sh<24 and sm<60 and ((eh<24 and em<60) or (eh==24 and em==0))
            slots.append({'slot_index':slot,'start_hour':sh,'start_minute':sm,
                'end_hour':eh,'end_minute':em,'clock_values_valid':valid})
        days.append({'day_index':day,'slots':slots})
    return days

def _decode_handle(abi,offset):
    return {'handle_mask':struct.unpack_from('<I',abi,offset)[0],
        'output_linkages':[{'output_slot_index':index,'linkage_enabled':bool(abi[offset+4+index])} for index in range(96)]}

def decode(raw):
    """Non-name configuration read; stored flags never prove hardware support.

    Schedules/regions are returned only to the caller-authorized private reader.
    Probes/reports must keep only shape/count metadata, never these values.
    """
    abi=sdk_view(raw)
    rectangles=[]
    for index in range(4):
        values=struct.unpack_from('<4H',abi,7644+index*8)
        rectangles.append(dict(zip(('left','top','width','height'),values),region_index=index))
    return {'contract':'private_GET1002_strict_compact1968_ABI7752_subset',
        'name_excluded':True,'reserved_channel_bytes_excluded':True,
        'video_format_code':struct.unpack_from('<I',abi,36)[0],
        'channel_name_overlay':{'show_code':struct.unpack_from('<I',abi,104)[0],
            'left':struct.unpack_from('<H',abi,108)[0],'top':struct.unpack_from('<H',abi,110)[0]},
        'signal_lost':{'enable_code':abi[112],**_decode_handle(abi,116),'days':_schedule(abi,216)},
        'motion':{'sensitivity_code':abi[6912],'handle_enabled_code':abi[6913],
            'display_enabled_code':abi[6914],**_decode_handle(abi,6916),
            'scope_rows':64,'scope_columns':96,'scope':[[bool(x) for x in abi[768+row*96:768+(row+1)*96]] for row in range(64)],
            'days':_schedule(abi,7016),'record_channel_flags':[bool(x) for x in abi[7240:7304]]},
        'tamper':{'enable_code':struct.unpack_from('<I',abi,7304)[0],
            'rectangle':dict(zip(('left','top','width','height'),struct.unpack_from('<4H',abi,7308))),
            **_decode_handle(abi,7316),'days':_schedule(abi,7416)},
        'privacy':{'enabled_code':struct.unpack_from('<I',abi,7640)[0],'rectangles':rectangles},
        'osd':{'show_code':struct.unpack_from('<I',abi,7676)[0],
            'left':struct.unpack_from('<H',abi,7680)[0],'top':struct.unpack_from('<H',abi,7682)[0],
            'type_code':abi[7684],'week_code':abi[7685],'attribute_code':abi[7686],'hour_code':abi[7687],
            'font_size_code':abi[7688],'color_type_code':abi[7689],'alignment_code':abi[7690],
            'millisecond_code':abi[7691],'color_rgb':list(abi[7692:7695]),
            'boundary_code':struct.unpack_from('<I',abi,7696)[0],'background_rgb':list(abi[7700:7703]),
            'background_mode_code':abi[7704],'vertical_boundary_code':abi[7705],
            'horizontal_boundary_code':abi[7706],'angle_enabled_code':abi[7707],
            'tilt_left':struct.unpack_from('<H',abi,7708)[0],'tilt_top':struct.unpack_from('<H',abi,7710)[0]},
        'reserved_structure_semantics_unmapped':True,'ignored_compact_handle_bytes':12,
        'ignored_extra_motion_channel_bytes':8,'hardware_availability_verified':False,
        'recorded_media_or_actual_alarm_operation_verified':False,'GET_normalization_only':True}

class PictureConfigReader:
    """Single GET with no retries; caller session owns authorization/cancellation."""
    def __init__(self,device):self.device=device
    def read(self,channel):
        existing.group_channel('osd',channel)
        raw=existing.Settings(self.device).read(WIRE_GET,struct.pack('!I',channel))
        return decode(raw)
