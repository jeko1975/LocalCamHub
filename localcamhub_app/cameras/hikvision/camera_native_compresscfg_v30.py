# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET1040 read-contract extension, never an encoding SET adapter.

Reuse the integrated native Settings read transport and numeric field view.
Add only the version, average-bitrate WORDs and stream-type normalizations
independently compared with the SDK against synthetic responses.
"""
import struct
from localcamhub_app.cameras.hikvision import camera_native_settings as existing

SDK_GET=1040
WIRE_GET=0x110040
SIZE=116
BASES=(4,32,60,88)
ROLES=('normal_recording','reserved_record','event_recording','network_transfer')
FRAME_RATES={1:1/16,2:1/8,3:1/4,4:1/2,5:1,6:2,7:4,8:6,9:8,10:10,
    11:12,12:16,13:20,14:15,15:18,16:22,17:25,18:30,19:35,20:40,21:45,
    22:50,23:55,24:60,25:3,26:5,27:7,28:9,29:100,30:120,31:24,32:48,33:8.3}
VIDEO_CODECS={0:'private_h264',1:'h264',2:'mpeg4',7:'mjpeg',8:'mpeg2',9:'svac',10:'h265'}
AUDIO_CODECS={0:'g722',1:'g711_ulaw',2:'g711_alaw',5:'mp2l2',6:'g726',7:'aac',8:'pcm',12:'aac_lc',13:'aac_ld',14:'opus',15:'mp3'}

class CompressionConfigError(ValueError):
    """Input does not match the strict evidenced GET116-byte profile."""

def stream_type_sdk(value,*,event=False):
    """SDK GET normalization, independently checked for all256 BYTE values.

    Event enable/auto normalization differs from the other three ABI records.
    These are GET results, not a reverse mapping suitable for writes.
    """
    if type(value) is not int or not 0<=value<=255:
        raise CompressionConfigError('Invalid stream-type code.')
    if value==254 or (event and value==126):return value
    if event:return (value&128)|(0 if value&127==1 else 1)
    return 0 if value==1 else 1

def sdk_view(raw):
    """Produce the SDK-confirmed read ABI without changing preserved wire data.

    The integrated UI view accepts only a small stream-type subset. Neutralizing
    those four bytes in a private copy permits reuse of its correct existing
    DWORD/WORD conversion, then observed per-role GET normalization is applied.
    Reserved bytes are preserved because the reference SDK preserves them.
    """
    if not isinstance(raw,(bytes,bytearray)) or len(raw)!=SIZE:
        raise CompressionConfigError('Unverified encoding response size.')
    if struct.unpack_from('!I',raw)[0]!=SIZE:
        raise CompressionConfigError('Unverified encoding structure version.')
    copied=bytearray(raw)
    for base in BASES:copied[base]=0
    out=bytearray(existing.view('encoding',copied))
    for index,base in enumerate(BASES):
        out[base]=stream_type_sdk(raw[base],event=index==2)
        struct.pack_into('<H',out,base+26,struct.unpack_from('!H',raw,base+26)[0])
    return bytes(out)

def decode(raw):
    """Return non-identity read fields, not physical support/completeness claims.

    Nominal frame-rate codes do not establish captured frame count or continuity.
    Unknown numeric codes remain visible, with no fabricated semantic name.
    The second ABI record is reserved and is never presented as an active stream.
    """
    abi=sdk_view(raw);records=[]
    for index,base in enumerate(BASES):
        stream=abi[base];fps=struct.unpack_from('<I',abi,base+8)[0]
        bitrate=struct.unpack_from('<I',abi,base+4)[0]
        average=struct.unpack_from('<H',abi,base+26)[0]
        records.append({'record_index':index,'role':ROLES[index],
            'reserved_record':index==1,'stream_type_wire_code':raw[base],
            'stream_type_sdk_code':stream,'event_enabled_code':bool(stream&128) if index==2 else None,
            'stream_type_auto':stream==254,'resolution_code':abi[base+1],
            'bitrate_type_code':abi[base+2],'picture_quality_code':abi[base+3],
            'video_bitrate_code':bitrate,'video_bitrate_auto':bitrate==0xfffffffe,
            'video_frame_rate_code':fps,'nominal_video_fps':FRAME_RATES.get(fps),
            'frame_rate_full_code':fps==0,'frame_rate_auto_code':fps==0xfffffffe,
            'iframe_interval_code':struct.unpack_from('<H',abi,base+12)[0],
            'bp_frame_interval_code':abi[base+14],
            'video_encoding_code':abi[base+16],'video_encoding':VIDEO_CODECS.get(abi[base+16]),
            'audio_encoding_code':abi[base+17],'audio_encoding':AUDIO_CODECS.get(abi[base+17]),
            'video_complexity_code':abi[base+18],'svc_code':abi[base+19],
            'format_code':abi[base+20],'audio_bitrate_code':abi[base+21],
            'stream_smooth_code':abi[base+22],'audio_sampling_rate_code':abi[base+23],
            'smart_codec_code':abi[base+24],'depth_map_code':abi[base+25],
            'average_video_bitrate_code':average,'average_video_bitrate_custom_code':bool(average&0x8000),
            'physical_stream_presence_verified':False})
    return {'contract':'private_GET1040_strict_116_byte_subset','records':records,
        'reserved_byte_per_record_semantics_unmapped':1,'reserved_record_bytes':28,
        'hardware_availability_verified':False,
        'source_frame_count_or_continuity_verified':False,'GET_normalization_only':True}

class CompressionConfigReader:
    """One GET; caller session owns authorization/deadline/cancellation."""
    def __init__(self,device):self.device=device
    def read(self,channel):
        existing.group_channel('encoding',channel)
        raw=existing.Settings(self.device).read(WIRE_GET,struct.pack('!I',channel))
        return decode(raw)
