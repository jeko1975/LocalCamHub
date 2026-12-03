# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private read-only native diagnostics; never selected by production HTTP.

Device and disk GETs were compared to the reference SDK, Mostra first.
Work-state supports the verified six/eight-client layouts and masks client
addresses unless explicitly requested. Reserved bytes stay unmapped. No write, format,
restart, motor or preset operation is provided. Never log raw device responses.
"""
import struct
import ipaddress
from datetime import date
from localcamhub_app.cameras.sd_recordings import RecordingError

DEVICE_GET=0x1110c2
DISKS_GET=0x111050
WORK_STATE_GET=0x111070
GETS=frozenset((DEVICE_GET,DISKS_GET,WORK_STATE_GET))
# Login gate (tools/server_login_gates_capture.py --disks-form, test_disks_login_form_fixtures.json):
# with bit 4 of byte 64 of the second login reply set, NET_DVR_GetDVRConfig(GET_HDCFG_V40) sends
# 0x116119 with family 0x63000002, lChannel as BE16 at 30:32 and as a BE32 tail, instead of
# 0x111050; it accepts the same 4760-byte reply (no other length) and returns the same structure
# (6 bodies x lChannel 0xFFFFFFFF/0/1/2). disks() sends that form with lChannel 0xFFFFFFFF, the
# server probe's value. Bytes 63 and 64 also reach structure bytes 133 and 137 of the SDK's
# GET_DEVICECFG_V40 output; device_info() does not return those fields.
DISKS_LOGIN_GATE=(64,0x10)
DISKS_GET_GATED=0x116119
DISKS_GATED_FAMILY=0x63000002
DISKS_GATED_CHANNEL=0xFFFFFFFF

def disks_gated(device):
    info=getattr(device,'login_info',None);byte,mask=DISKS_LOGIN_GATE
    return type(info) in (bytes,bytearray) and len(info)>byte and bool(info[byte]&mask)

def disks_request(device):
    """The disk GET as NET_DVR_GetDVRConfig(GET_HDCFG_V40, 0xFFFFFFFF) sends it for this login."""
    if not disks_gated(device):return device.command(DISKS_GET)
    packet=bytearray(device.command(DISKS_GET_GATED,struct.pack('!I',DISKS_GATED_CHANNEL)))
    struct.pack_into('!I',packet,4,DISKS_GATED_FAMILY);struct.pack_into('!H',packet,30,DISKS_GATED_CHANNEL&0xffff)
    return bytes(packet)
DISK_CONFIG_STATES={0:'normal',1:'unformatted',2:'error',3:'smart_warning',4:'unmatched',
    5:'sleeping',6:'offline',7:'expandable',10:'repairing',11:'formatting',
    12:'awaiting_format',13:'unmounted',14:'absent',15:'deleting',16:'locked'}
DISK_WORK_STATES={0:'active',1:'sleeping',2:'abnormal',3:'sleep_error',4:'unformatted',
    5:'unreachable',6:'formatting',7:'full',8:'other_error'}
DEVICE_STATES={0:'normal',1:'high_cpu',2:'hardware_error'}
WORK_LAYOUTS={11704:6,14776:8}

def _word(raw,offset):return struct.unpack_from('!I',raw,offset)[0]

def _sized(raw,size):
    if len(raw)!=size or _word(raw,0)!=size:
        raise RecordingError('Formato diagnostico non verificato: rilettura necessaria.')

def build_date(code):
    """Verified relative-year firmware layout; invalid/unknown dates stay unknown."""
    if not code or code>>16>99:return None
    try:return date(2000+(code>>16),(code>>8)&255,code&255).isoformat()
    except ValueError:return None

def version_text(code):
    if not code:return None
    if code>>24:return f'{code>>24}.{(code>>16)&255}.{code&65535}'
    return f'{code>>16}.{code&65535}'

def device_info(raw):
    """Read a mapped V40 reply without returning device names or serial numbers.

    Version/build values remain unsigned reference codes: old and new firmware
    use different display conventions. Capability bits do not prove operation.
    """
    _sized(raw,180)
    model=raw[140:164].split(b'\0',1)[0]
    if any(value<32 or value>126 for value in model):
        raise RecordingError('Nome modello diagnostico non verificato.')
    dsp_date=build_date(_word(raw,104))
    return {'model':model.decode('ascii'),'firmware_version_code':_word(raw,92),
        'firmware_version':version_text(_word(raw,92)),'firmware_build_date':build_date(_word(raw,96)),
        'dsp_version':version_text(_word(raw,100)),'dsp_build_date':dsp_date,
        'dsp_build_code':_word(raw,104)+2000*65536 if dsp_date else None,
        'firmware_build_code':_word(raw,96),'dsp_version_code':_word(raw,100),
        'dsp_build_wire_code':_word(raw,104),'panel_version_code':_word(raw,108),
        'hardware_version_code':_word(raw,112),'disk_count':raw[122],
        'analog_channel_count':raw[124],'first_analog_channel':raw[125],
        'ip_channel_count':raw[131]+256*raw[170],
        'device_type_wire_code':struct.unpack_from('!H',raw,138)[0],
        'device_class_wire_code':struct.unpack_from('!H',raw,172)[0],
        'sdk_normalizations_unmapped':['support_flags','device_type','device_class']}

def disk_info(raw):
    """Disk configuration GET, not work-state: their status enums differ."""
    _sized(raw,4760)
    count=_word(raw,4)
    if count>33:raise RecordingError('Numero dischi diagnostico non verificato.')
    disks=[];seen=set()
    for slot in range(count):
        base=8+slot*144;number,capacity,free,state=struct.unpack_from('!4I',raw,base)
        if number>32 or number in seen:
            raise RecordingError('Identificativi dischi diagnostici non verificati.')
        seen.add(number)
        disks.append({'slot':slot,'number':number,'capacity_mb':capacity,'free_mb':free,
            'state_code':state,'state':DISK_CONFIG_STATES.get(state,'unknown'),
            'attribute_code':raw[base+16],'type_code':raw[base+17],
            'group':_word(raw,base+20),'recycling_code':raw[base+24],
            'storage_type_flags':_word(raw,base+28),
            'picture_capacity_mb':_word(raw,base+32),'picture_free_mb':_word(raw,base+36)})
    return {'reported_count':count,'disks':disks}

def work_state(raw,*,include_client_addresses=False):
    """Decode the two verified work-state layouts without the SDK buffer limit.

    Zero disk slots do not establish the presence of a healthy disk. Consumers
    must use disk_info's reported disk count/number, not infer it from this list.
    """
    if type(include_client_addresses) is not bool:raise ValueError('Scelta degli indirizzi diagnostici non valida.')
    if len(raw) not in WORK_LAYOUTS:raise RecordingError('Formato dello stato camera non verificato.')
    links=WORK_LAYOUTS[len(raw)];stride=28+24*links
    state=_word(raw,0);disks=[]
    for slot in range(33):
        capacity,free,code=struct.unpack_from('!3I',raw,4+slot*12)
        disks.append({'slot':slot,'capacity_mb':capacity,'free_mb':free,'state_code':code,
            'state':DISK_WORK_STATES.get(code,'unknown') if capacity else 'unverified_slot'})
    channels=[]
    for slot in range(64):
        base=400+slot*stride;end=base+12+24*links
        record,signal,hardware=raw[base:base+3]
        entry={'slot':slot,'recording_code':record,'signal_code':signal,'hardware_code':hardware,
            'recording':bool(record) if record in (0,1) else None,
            'signal_lost':bool(signal) if signal in (0,1) else None,
            'hardware_error':bool(hardware) if hardware in (0,1) else None,
            'bitrate':_word(raw,base+4),'client_count':_word(raw,base+8),
            'ip_link_count':_word(raw,end),'exceeds_link_limit_code':raw[end+4],
            'all_clients_bitrate':_word(raw,end+8),'channel_number_code':_word(raw,end+12),
            'address_slots':links}
        # A zero/sentinel channel number is not evidence of an active channel.
        entry['channel_number_valid']=entry['channel_number_code'] not in (0,0xffffffff)
        if include_client_addresses:
            entry['client_addresses']=[]
            for index in range(links):
                address=raw[base+12+index*24:base+36+index*24]
                entry['client_addresses'].append({'ipv4':str(ipaddress.IPv4Address(address[:4][::-1])) if any(address[:4]) else None,
                    'ipv6':str(ipaddress.IPv6Address(address[4:20])) if any(address[4:20]) else None})
        channels.append(entry)
    tail=400+64*stride
    # The SDK converts the network WORD into its two ABI audio-status bytes.
    audio=list(raw[tail+260:tail+262][::-1])
    return {'device_state_code':state,'device_state':DEVICE_STATES.get(state,'unknown'),
        'disk_slots':disks,'channels':channels,'client_slots_per_channel':links,
        'alarm_inputs':list(raw[tail:tail+160]),'alarm_outputs':list(raw[tail+160:tail+256]),
        'local_display_code':_word(raw,tail+256),'audio_channel_codes':audio,
        'redacted_sections':[] if include_client_addresses else ['client_addresses'],
        'unmapped_sections':['reserved_bytes']}

class Diagnostics:
    """An authenticated candidate session with a closed GET-only command list."""
    def __init__(self,device):self.device=device
    def wifi(self):
        from localcamhub_app.cameras.hikvision.camera_native_wifi import Wifi
        return Wifi(self.device)
    def _read(self,command,packet=None):
        if command not in GETS:raise ValueError('Comando fuori dalle letture diagnostiche.')
        with self.device.wire() as wire:
            wire.send(packet if packet is not None else self.device.command(command));_,status,_,data=wire.frame()
        if status!=1:
            # A rejection/busy response never means globally unsupported.
            raise RecordingError('Lettura diagnostica non confermata dalla telecamera.')
        return data
    def device_info(self):return device_info(self._read(DEVICE_GET))
    def disks(self):return disk_info(self._read(DISKS_GET,disks_request(self.device)))
    def work_state(self,*,include_client_addresses=False):
        # Validate privacy choice before any network access.
        if type(include_client_addresses) is not bool:raise ValueError('Scelta degli indirizzi diagnostici non valida.')
        return work_state(self._read(WORK_STATE_GET),include_client_addresses=include_client_addresses)
