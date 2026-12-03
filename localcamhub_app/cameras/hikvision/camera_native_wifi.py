# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private Wi-Fi survey/profile/status reads. No reconnect or AP selection.

Keep duplicate SSIDs as distinct scan entries. The legacy survey has no BSSID:
an entry index is not a stable AP identity. Never use the camera's interface MAC
as a destination AP, and never log raw profile replies (they contain key material).
"""
import hashlib
import struct
from collections import Counter
from localcamhub_app.cameras.sd_recordings import RecordingError

READS={'scan':(0x20140,0x63000000,b''),'profile':(0x20141,0x63000001,b''),
       'status':(0x20145,0x63000002,struct.pack('!i',-1))}

def _sized(raw,size):
    if len(raw)!=size or struct.unpack_from('!I',raw)[0]!=size:
        raise RecordingError('Formato Wi-Fi non verificato: nessuna modifica eseguita.')

def _ssid(raw):
    value=bytes(raw).split(b'\0',1)[0]
    return {'ssid':value.decode('utf-8',errors='replace'),'ssid_id':hashlib.sha256(value).hexdigest()}

def survey(raw):
    _sized(raw,1048);count=struct.unpack_from('!I',raw,4)[0]
    if count>20:raise RecordingError('Elenco Wi-Fi oltre il formato verificato.')
    networks=[]
    for index in range(count):
        base=8+index*52;mode,security,channel,signal,speed=struct.unpack_from('!5I',raw,base+32)
        if signal>100:raise RecordingError('Scala del segnale Wi-Fi non verificata.')
        networks.append({'scan_index':index,**_ssid(raw[base:base+32]),'mode_code':mode,
            'security_code':security,'channel':channel,'signal_percent':signal,'speed_mbps':speed/100})
    groups=Counter(item['ssid_id'] for item in networks)
    return {'networks':networks,'duplicate_ssid_groups':sorted(n for n in groups.values() if n>1),
        'signal_unit':'percent','bssid_available':False,'ap_selection_verified':False}

def profile(raw):
    _sized(raw,236)
    # Only the SSID and non-secret scalar fields leave this function. In
    # particular, bytes 88..235 may contain the Wi-Fi key and stay private.
    return {**_ssid(raw[48:80]),'mode_code':struct.unpack_from('!I',raw,80)[0],
        'security_code':struct.unpack_from('!I',raw,84)[0],
        'enabled':not bool(raw[18]) if raw[18] in (0,1) else None,
        'bssid_available':False,'ap_selection_verified':False}

def connection_status(raw):
    # This reply starts with little-endian format version 1, not an SDK dwSize.
    # The error code at offset 8 is network-order; the SDK inserts its ABI size.
    if len(raw)!=256 or struct.unpack_from('<I',raw)[0]!=1:
        raise RecordingError('Versione dello stato Wi-Fi non verificata.')
    state=raw[4]
    return {'state_code':state,'state':{1:'connected',2:'disconnected',3:'connecting'}.get(state,'unknown'),
        'error_code':struct.unpack_from('!I',raw,8)[0],'error_valid':state==2}

class Wifi:
    def __init__(self,device):self.device=device
    def _read(self,kind):
        if kind not in READS:raise ValueError('Sono ammesse soltanto letture Wi-Fi.')
        command,family,body=READS[kind];packet=self.device.command(command,body)
        packet=packet[:4]+struct.pack('!I',family)+packet[8:]
        with self.device.wire() as wire:
            wire.send(packet);_,status,_,data=wire.frame()
        if status!=1:raise RecordingError('Lettura Wi-Fi non confermata dalla telecamera.')
        return data
    def scan(self):return survey(self._read('scan'))
    def profile(self):return profile(self._read('profile'))
    def status(self):return connection_status(self._read('status'))
