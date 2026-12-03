# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Local-test network/capability candidate. No HTTP route or production selection.

NTP read and SET serialization were compared with the SDK, Mostra first.
Actual NTP writes remain unverified: changing synchronization may change clocks.
Capability declarations never establish operational support on their own.
"""
import hashlib
import ipaddress
import re
import struct
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.sd_recordings import RecordingError

NETWORK_GET=0x110000

def _network_address(raw,offset):
    return {'ipv4':str(ipaddress.IPv4Address(bytes(raw[offset:offset+4][::-1]))),
            'ipv6':str(ipaddress.IPv6Address(bytes(raw[offset+4:offset+20])))}

def read_network(raw,*,include_addresses=False):
    """Decode the verified 492-byte network GET; never expose PPPoE credentials.

    Addresses, MAC and resolver identity are omitted by default. The opt-in is
    for private owner diagnostics only, not permission to expose a public API.
    Empty interface slots are format slots, not evidence of physical hardware.
    Other wire variants and reserved fields remain unverified; no SET is offered.
    """
    if type(include_addresses) is not bool:raise ValueError('Scelta degli indirizzi di rete non valida.')
    if len(raw)!=492 or struct.unpack_from('!I',raw)[0]!=492:
        raise RecordingError('Formato di rete non verificato: nessuna modifica eseguita.')
    interfaces=[]
    for slot in range(2):
        base=4+64*slot
        kind,port,mtu=struct.unpack_from('!IHH',raw,base+48)
        entry={'slot':slot,'type_code':kind,'service_port':port,'mtu':mtu,
               'ethernet_port_code':raw[base+62]}
        if include_addresses:
            entry.update(address=_network_address(raw,base),mask=_network_address(raw,base+24),
                         mac=':'.join(f'{value:02x}' for value in raw[base+56:base+62]))
        interfaces.append(entry)
    dhcp=raw[210];ipv6=raw[211];pppoe=struct.unpack_from('!I',raw,388)[0]
    value={'interfaces':interfaces,'dhcp_code':dhcp,'dhcp_enabled':bool(dhcp) if dhcp in (0,1) else None,
           'ipv6_mode_code':ipv6,'ipv6_mode':{0:'router_advertisement',1:'manual',2:'dhcp'}.get(ipv6,'unknown'),
           'http_port':struct.unpack_from('!H',raw,334)[0],
           'alarm_host_port':struct.unpack_from('!H',raw,208)[0],
           'private_discovery_code':raw[212],'onvif_discovery_code':raw[213],'dns_mode_code':raw[214],
           'pppoe_enabled_code':pppoe,'pppoe_enabled':bool(pppoe) if pppoe in (0,1) else None,
           'redacted_sections':['pppoe_credentials']+([] if include_addresses else ['addresses','mac','resolver']),
           'unmapped_sections':['reserved_bytes','resolver_port']}
    if include_addresses:
        value['addresses']={name:_network_address(raw,offset) for name,offset in
                            [('alarm_host',180),('dns1',220),('dns2',244),('multicast',340),('gateway',364),('pppoe',444)]}
        resolver=raw[268:332].split(b'\0',1)[0]
        # Do not pass through an arbitrary URL, embedded credentials or controls.
        value['resolver']=resolver.decode('ascii') if re.fullmatch(rb'[A-Za-z0-9._-]{0,64}',resolver) else None
    return value


def patch_network(raw,expected_revision,changes):
    """Prepare selected network bytes locally. This function performs no I/O.

    Not a device save API: physical writes/reconnection remain unverified.
    Unknown bytes (including existing PPPoE credentials) are preserved, never
    decoded or accepted as editable fields. The returned complete wire payload
    can contain those original secret bytes: never log or publish it.
    """
    if not isinstance(raw,(bytes,bytearray)):
        raise RecordingError('Formato di rete non verificato: nessuna modifica eseguita.')
    raw=bytes(raw)
    read_network(raw)
    if not isinstance(expected_revision,str) or not re.fullmatch('[0-9a-f]{64}',expected_revision) or revision(raw)!=expected_revision:
        raise RecordingError('Impostazioni di rete cambiate: rileggere prima di preparare la modifica.')
    if not isinstance(changes,dict) or not 1<=len(changes)<=32:
        raise ValueError('Nessun parametro di rete modificabile.')
    scalar={'http_port':(334,'H',1,65535),'alarm_host_port':(208,'H',0,65535),
            'ipv6_mode_code':(211,'B',0,2),'private_discovery_code':(212,'B',0,2),
            'onvif_discovery_code':(213,'B',0,2),'dns_mode_code':(214,'B',0,2)}
    addresses={f'{name}_{version}':(offset+(4 if version=='ipv6' else 0),version,False)
               for name,offset in [('dns1',220),('dns2',244),('gateway',364)] for version in ('ipv4','ipv6')}
    for slot in range(2):
        base=4+64*slot;prefix=f'interface_{slot}_'
        scalar[prefix+'service_port']=(base+52,'H',1,65535)
        scalar[prefix+'mtu']=(base+54,'H',576,9000)
        addresses[prefix+'ipv4']=(base,'ipv4',False)
        addresses[prefix+'ipv6']=(base+4,'ipv6',False)
        addresses[prefix+'mask']=(base+24,'ipv4',True)
    allowed=set(scalar)|set(addresses)|{'dhcp_enabled'}
    if set(changes)-allowed:raise ValueError('Parametro di rete non modificabile dal candidato.')
    result=bytearray(raw)
    for key,value in changes.items():
        if key=='dhcp_enabled':
            if type(value) is not bool:raise ValueError('Abilitazione DHCP non valida.')
            result[210]=int(value)
        elif key in scalar:
            offset,fmt,low,high=scalar[key]
            if type(value) is not int or not low<=value<=high:raise ValueError('Porta, codice o MTU non validi.')
            struct.pack_into('!'+fmt,result,offset,value)
        else:
            offset,version,mask=addresses[key]
            if not isinstance(value,str) or '%' in value:raise ValueError('Indirizzo di rete non valido.')
            try:address=(ipaddress.IPv4Address if version=='ipv4' else ipaddress.IPv6Address)(value)
            except ValueError:raise ValueError('Indirizzo di rete non valido.') from None
            if mask:
                inverse=(2**32-1)^int(address)
                if inverse&(inverse+1):raise ValueError('Maschera IPv4 non contigua.')
            elif address.is_multicast or address.is_loopback or version=='ipv4' and int(address)==2**32-1:
                raise ValueError('Usare un indirizzo unicast di rete.')
            result[offset:offset+len(address.packed)]=address.packed[::-1] if version=='ipv4' else address.packed
    return bytes(result)

NTP_GET=0x20112
NTP_SET=0x20113
CAPABILITIES={
    'basic':(1,'BasicCapability',False),
    'network':(2,'NetworkSetting',False),
    'ptz':(17,'PTZAbility',True),
    'recording':(17,'RecordAbility',False),
    'events':(17,'EventAbility',True),
    'analytics':(17,'VcaDevAbility',False),
}
FLAGS=frozenset(('AudioInNum','AudioOutNum','AudioTalkNum','IRSupport','Ipv6Support','MotionDetectAlarmSupport',
                 'MultipleStreamSupport','NtpSupport','PtzSupport','RtspSupport','SDSupport','SubStreamSupport',
                 'WiFiSupport','patrolNum','presetNum','RecordScheduleNum'))

def revision(raw):return hashlib.sha256(raw).hexdigest()

def read_ntp(raw):
    if len(raw)!=80:raise RecordingError('Formato NTP non verificato: nessuna modifica eseguita.')
    try:server=raw[:64].split(b'\0',1)[0].decode('ascii')
    except UnicodeError:raise RecordingError('Formato del server NTP non verificato.') from None
    if any(ord(c)<32 or ord(c)>126 for c in server) or raw[66] not in (0,1):raise RecordingError('Parametri NTP non verificati.')
    return {'server':server,'interval_hours':struct.unpack_from('!H',raw,64)[0],'enabled':bool(raw[66]),
            'timezone_hour':struct.unpack_from('b',raw,67)[0],'timezone_minute':struct.unpack_from('b',raw,68)[0],
            'port':struct.unpack_from('!H',raw,70)[0],'revision':revision(raw)}

def hostname(value):
    if not isinstance(value,str) or not 1<=len(value)<=63 or not value.isascii():raise ValueError('Server NTP non valido.')
    try:ipaddress.ip_address(value);return value
    except ValueError:pass
    if any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?',part) for part in value.removesuffix('.').split('.')):raise ValueError('Usare solo un nome server o un indirizzo IP NTP.')
    return value

def patch_ntp(raw,changes):
    """Patch only the four mapped writable fields; preserve timezone/reserved bytes."""
    before=read_ntp(raw)
    if not isinstance(changes,dict) or not changes or set(changes)-{'server','interval_hours','enabled','port'}:raise ValueError('Parametri NTP non modificabili.')
    result=bytearray(raw)
    for key,value in changes.items():
        if value==before[key] and type(value) is type(before[key]):continue
        if key=='enabled':
            if type(value) is not bool:raise ValueError('Abilitazione NTP non valida.')
            result[66]=int(value)
        elif key=='server':result[:64]=hostname(value).encode('ascii').ljust(64,b'\0')
        else:
            if type(value) is not int or not 1<=value<=65535:raise ValueError('Intervallo o porta NTP non validi.')
            struct.pack_into('!H',result,64 if key=='interval_hours' else 70,value)
    after=read_ntp(result)
    if after['enabled']:
        hostname(after['server'])
        if not after['interval_hours'] or not after['port']:raise ValueError('Completare i parametri prima di abilitare NTP.')
    return bytes(result)

def capability_summary(data,root):
    unavailable={'status':'unverified','nodes':[],'flags':{}}
    if not data or len(data)>1024**2 or b'<!' in data:return unavailable
    start=data.find(b'<')
    if start<0:return unavailable
    try:tree=ET.fromstring(data[start:].split(b'\0',1)[0])
    except ET.ParseError:return unavailable
    if tree.tag.rsplit('}',1)[-1]!=root:return unavailable
    elements=list(tree.iter())
    if len(elements)>4096:return unavailable
    names={node.tag.rsplit('}',1)[-1] for node in elements}
    if any(len(name)>256 for name in names):return unavailable
    flags={}
    for node in elements:
        name=node.tag.rsplit('}',1)[-1];text=(node.text or '').strip()
        if name in FLAGS and (text.lower() in ('true','false') or re.fullmatch(r'[0-9]{1,6}',text)):flags[name]=text
    return {'status':'declared_not_operationally_verified','nodes':sorted(names),'flags':flags}

class Network:
    """Requires an authenticated native session. Production control never calls it."""
    def __init__(self,device):self.device=device
    def _read(self,command,body=b''):
        packet=self.device.command(command,body)
        if command in (0x11000,NETWORK_GET):packet=packet[:4]+struct.pack('!I',0x63000002 if command==0x11000 else 0x63000001)+packet[8:]
        with self.device.wire() as wire:
            wire.send(packet);_,status,_,data=wire.frame()
        if command==0x11000 and status in (17,23,1000):return b''
        if status!=1:raise RecordingError('Lettura delle funzioni aggiuntive non confermata.')
        return data
    def configuration(self,*,include_addresses=False):
        # Validate before contacting a camera, even when its reply would be masked.
        if type(include_addresses) is not bool:raise ValueError('Scelta degli indirizzi di rete non valida.')
        return read_network(self._read(NETWORK_GET),include_addresses=include_addresses)
    def ntp(self):return read_ntp(self._read(NTP_GET))
    def save_ntp(self,expected_revision,changes):
        raw=self._read(NTP_GET)
        if revision(raw)!=expected_revision:raise RecordingError('Impostazioni NTP cambiate: rileggere prima di salvare.')
        updated=patch_ntp(raw,changes)
        if updated!=raw:
            # Check all bytes again immediately before sending; no automatic SET retry.
            if self._read(NTP_GET)!=raw:raise RecordingError('Impostazioni NTP cambiate: rileggere prima di salvare.')
            try:
                with self.device.wire() as wire:
                    wire.send(self.device.command(NTP_SET,updated));family,status,_,reply=wire.frame()
                if family!=1 or status!=1 or reply:raise native.NativeError('Conferma NTP non valida.')
            except native.NativeError:raise RecordingError('Salvataggio NTP inviato: rileggere prima di riprovare.') from None
        try:actual=self.ntp()
        except (native.NativeError,RecordingError):raise RecordingError('Salvataggio NTP inviato: rilettura necessaria prima di riprovare.') from None
        return {'settings':actual,'verified':all(actual[key]==value for key,value in changes.items())}
    def capabilities(self,kind,channel=1):
        if kind not in CAPABILITIES or type(channel) is not int or not 1<=channel<=64:raise ValueError('Richiesta capacita non valida.')
        code,root,channel_specific=CAPABILITIES[kind]
        xml=b'' if code in (1,2) else (f'<{root} version="2.0">'+(f'<channelNO>{channel}</channelNO>' if channel_specific else '')+f'</{root}>').encode()
        data=self._read(0x11000,struct.pack('!I',code)+xml)
        return capability_summary(data,root)
