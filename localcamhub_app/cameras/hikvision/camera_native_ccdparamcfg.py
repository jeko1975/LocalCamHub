# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private GET1067 full-read extension, with no image/IR/setting write path.

Reuse the integrated native Settings transport and its correct image UI view.
Add only version/field normalization independently compared with the SDK.
"""
import struct
from localcamhub_app.cameras.hikvision import camera_native_settings as existing

SDK_GET=1067
WIRE_GET=0x111096
SIZE=152
EXTRA_DWORDS=(16,36,40,88,92,96,100,136,140)
SDK_ZERO_RANGES=((14,16),(30,32),(86,88),(104,108))
DAY_NIGHT={0:'day',1:'night',2:'auto',3:'scheduled',4:'alarm_input_trigger',
    5:'auto_no_light',6:'black_light',7:'auto_black_light',8:'scheduled_black_light'}
WHITE_BALANCE={0:'manual',1:'auto_1',2:'auto_2',3:'locked',4:'outdoor',5:'indoor',
    6:'fluorescent',7:'sodium',8:'auto_track',9:'one_push',10:'auto_outdoor',
    11:'auto_sodium',12:'mercury',13:'auto',14:'incandescent',15:'warm_light',16:'natural_light'}

class CCDParamError(ValueError):
    """Input does not match the independently evidenced GET152-byte profile."""

def sdk_view(raw):
    """SDK-compatible GET-only view; never reuse this normalization for SET.

    The SDK zeros10 reserved bytes and swaps the reserved DWORD at offset40;
    other reserved bytes are preserved. The
    original raw buffer and the integrated preserved-wire SET codec are intact.
    """
    if not isinstance(raw,(bytes,bytearray)) or len(raw)!=SIZE:
        raise CCDParamError('Unverified image response size.')
    if struct.unpack_from('!I',raw)[0]!=SIZE:
        raise CCDParamError('Unverified image structure version.')
    out=bytearray(existing.view('image',raw))
    for offset in EXTRA_DWORDS:
        struct.pack_into('<I',out,offset,struct.unpack_from('!I',raw,offset)[0])
    for start,end in SDK_ZERO_RANGES:out[start:end]=bytes(end-start)
    return bytes(out)

FAMILY=0x63000002
MAX_CHANNEL=64
# Login gate (tools/server_login_gates_capture.py, then 36 cases: 6 structures x channels 1, 2,
# 3, 4, 13, 33): with bit 3 of byte 65 of the second login reply set, NET_DVR_GetDVRConfig(1067)
# sends the channel as a BE32 tail (36-byte request; the BE16 at 30:32 stays the channel) and
# reads the same structure from the same 152-byte reply; NET_DVR_SetDVRConfig(1068) sends the
# channel as BE32 followed by the first 148 bytes of the usual 152-byte payload (184-byte request).
IMAGE_LOGIN_GATE=(65,0x08)

def channel_tail_form(device):
    """True when the session's login reply selects the channel-tail form (IMAGE_LOGIN_GATE)."""
    info=getattr(device,'login_info',None);byte,mask=IMAGE_LOGIN_GATE
    return type(info) in (bytes,bytearray) and len(info)>byte and bool(info[byte]&mask)

def request_packet(device,channel):
    """GET1067 request for one lens, as NET_DVR_GetDVRConfig sends it (loopback bench,
    2026-11-28, test_ccdparamcfg_channel_sdk_fixtures.json): same command 0x111096 and
    family for every lChannel, empty tail, the channel as BE16 at bytes 30:32 (1, 2, 3,
    4, 13, 33 measured). The SDK reads the same structure from the same reply on every
    channel. Bytes 16:30 stay the native session's (the SDK puts a local adapter address
    at 24:30; the cameras accept zeros there, verified on the first lens)."""
    if type(channel) is not int or not 1<=channel<=MAX_CHANNEL:
        raise CCDParamError('Obiettivo fuori dal campo misurato.')
    tail=struct.pack('!I',channel) if channel_tail_form(device) else b''
    packet=bytearray(device.command(WIRE_GET,tail))
    struct.pack_into('!I',packet,4,FAMILY)
    struct.pack_into('!H',packet,30,channel)
    return bytes(packet)

def read_raw(device,channel):
    """One GET1067 for lens ``channel`` (SDK lChannel); returns the 152 wire bytes.
    Same acceptance as camera_native_settings.Settings.read: status 1, zero returned
    word, nothing retried."""
    from localcamhub_app.cameras.sd_recordings import RecordingError
    packet=request_packet(device,channel)
    with device.wire() as wire:
        wire.send(packet);_family,status,returned,data=wire.frame()
    if status!=1 or returned!=0:
        raise RecordingError('Risposta impostazioni non confermata: rileggere prima di salvare.')
    if len(data)!=SIZE:
        raise CCDParamError('Unverified image response size.')
    return bytes(data)

def read(device,channel):
    """SDK-compatible GET1067 view of lens ``channel`` (sdk_view of read_raw)."""
    return sdk_view(read_raw(device,channel))

def _bool(code):return bool(code) if code in (0,1) else None

def decode(raw):
    """Read documented fields without inferring hardware or physical effects.

    Thermal/lens fields stay numeric codes unless a meaning is documented.
    Configured night/light/PTZ flags never prove that a light or motor operated.
    No reserved bytes, identity strings or camera image is returned.
    """
    abi=sdk_view(raw)
    word=lambda offset:struct.unpack_from('<I',abi,offset)[0]
    mode=abi[72];wb=abi[20]
    start=(abi[74],abi[79],abi[80]);end=(abi[75],abi[81],abi[82])
    valid=lambda clock:clock[0]<24 and clock[1]<60 and clock[2]<60
    return {'contract':'private_GET1067_strict_152_byte_subset',
        'video_effect':{'brightness_code':abi[4],'contrast_code':abi[5],'sharpness_code':abi[6],
            'saturation_code':abi[7],'hue_code':abi[8],'enable_function_mask':abi[9],
            'smart_ir_bit_set':bool(abi[9]&1),'illumination_bit_set':bool(abi[9]&2),
            'light_inhibit_bit_set':bool(abi[9]&4),'unknown_enable_function_mask':abi[9]&~7,
            'light_inhibit_level_code':abi[10],'gray_level_code':abi[11]},
        'gain':{'level_code':abi[12],'user_set_code':abi[13],'maximum_db_code':word(16)},
        'white_balance':{'mode_code':wb,'mode':WHITE_BALANCE.get(wb),'red_gain_code':abi[21],'blue_gain_code':abi[22]},
        'exposure':{'mode_code':abi[28],'auto_aperture_level_code':abi[29],
            'video_exposure_microseconds':word(32),'user_set_exposure_code':word(36)},
        'gamma':{'enabled_code':abi[44],'enabled':_bool(abi[44]),'level_code':abi[45]},
        'wdr':{'enabled_code':abi[52],'level_1_code':abi[53],'level_2_code':abi[54],'contrast_code':abi[55]},
        'day_night':{'mode_code':mode,'mode':DAY_NIGHT.get(mode),
            'switch_schedule_code':abi[73],'switch_schedule_enabled':_bool(abi[73]),
            'begin_hour':start[0],'begin_minute':start[1],'begin_second':start[2],
            'end_hour':end[0],'end_minute':end[1],'end_second':end[2],
            'clock_values_valid':valid(start) and valid(end),
            'day_to_night_level_code':abi[76],'night_to_day_level_code':abi[77],
            'filter_time_code':abi[78],'alarm_trigger_state_code':abi[83]},
        'backlight':{'mode_code':abi[84],'level_code':abi[85],
            'position_x1_code':word(88),'position_y1_code':word(92),
            'position_x2_code':word(96),'position_y2_code':word(100)},
        'noise':{'mode_code':abi[108],'level_code':abi[109],'spatial_level_code':abi[110],
            'temporal_level_code':abi[111],'two_dimensional_enabled_code':abi[112],'two_dimensional_level_code':abi[113]},
        'power_line_frequency_code':abi[116],'iris_mode_code':abi[117],
        'mirror_code':abi[118],'digital_zoom_code':abi[119],'dead_pixel_detect_code':abi[120],
        'black_power_level_code':abi[121],'electronic_ptz_code':abi[122],
        'local_output_code':abi[123],'encoder_output_code':abi[124],'line_coding_code':abi[125],
        'dimmer_mode_code':abi[126],'palette_mode_code':abi[127],'enhanced_mode_code':abi[128],
        'dynamic_contrast_enabled_code':abi[129],'dynamic_contrast_level_code':abi[130],
        'jpeg_quality_code':abi[131],
        'cmos_capture':{'mode_code':abi[132],'brightness_gate_code':abi[133],
            'gain_1_code':abi[134],'gain_2_code':abi[135],
            'shutter_speed_1_code':word(136),'shutter_speed_2_code':word(140)},
        'filter_switch_code':abi[148],'focus_speed_code':abi[149],
        'auto_compensation_interval_minutes_code':abi[150],'scene_mode_code':abi[151],
        'SDK_zeroed_reserved_bytes':10,'reserved_DWORD_normalized_but_not_exposed':True,'other_reserved_semantics_unmapped':True,
        'channel_not_serialized':True,'hardware_availability_verified':False,
        'physical_image_light_lens_operation_verified':False,'GET_normalization_only':True}

class CCDParamReader:
    """One GET without channel tail; caller session owns authorization/deadline.

    The observed SDK GET1067 ignores lChannel. This reader has no per-lens
    selector and must not be presented as independently addressing a second lens.
    """
    def __init__(self,device):self.device=device
    def read(self):
        raw=existing.Settings(self.device).read(WIRE_GET,b'')
        return decode(raw)
