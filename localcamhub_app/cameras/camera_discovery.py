# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Owner-initiated LAN discovery. Results are untrusted suggestions, never saved.

No credentials, HTTP redirects, DNS resolution, pairing or cloud connections.
WS-Discovery and SADP replies are confined to their UDP source on the configured
LAN and must echo this scan's message identifiers. SADP is the Hikvision/EZVIZ
"inquiry" over UDP 37020 (multicast 239.255.255.250): only the read-only probe is
sent, never activation, password reset or network changes. The codec was written
from the message shapes documented by hiktools (MIT, read as text only) and
checked against owner cameras; no code was copied. Results are merged per
device: IP, MAC, serial, model, firmware and ports.
The optional TCP fallback checks only 554/2020 and never opens a video stream.
"""
import asyncio
import ipaddress
import re
import socket
import time
import uuid
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

SOAP='http://www.w3.org/2003/05/soap-envelope'
ADDRESS='http://schemas.xmlsoap.org/ws/2004/08/addressing'
DISCOVERY='http://schemas.xmlsoap.org/ws/2005/04/discovery'
DISCOVERY_11='http://docs.oasis-open.org/ws-dd/ns/discovery/2009/01'
MAX_RESULTS=64
MAX_PACKETS=128
MAX_TARGETS=254
SADP_PORT=37020
SADP_GROUP='239.255.255.250'

class DiscoveryError(ValueError):pass
class DiscoveryBusy(DiscoveryError):pass

def policy(config):
    try:
        network=ipaddress.IPv4Network(config['lan_network'])
        server=ipaddress.IPv4Address(config['ip'])
        if server not in network or server.is_loopback or server.is_multicast or server.is_unspecified:
            raise ValueError()
        if server in (network.network_address,network.broadcast_address):raise ValueError()
    except (KeyError,ValueError,TypeError):
        raise DiscoveryError('Rete locale del server non configurata correttamente.') from None
    return network,server

def local_host(value,network,server):
    try:
        address=ipaddress.IPv4Address(value)
        if address not in network or address.is_loopback or address.is_multicast or address.is_unspecified:
            return None
        if address in (server,network.network_address,network.broadcast_address):return None
        return str(address)
    except (ValueError,TypeError):return None

def clean(value,limit=100):
    if not isinstance(value,str):return ''
    return ''.join(char for char in value if char.isprintable())[:limit].strip()

def identify_hint(hint,config):
    """QR identity hints only. Never import credentials or follow an encoded URL."""
    if not isinstance(hint,dict):raise DiscoveryError('Dati identificativi non validi.')
    network,server=policy(config);result={}
    for key in ('label','model','manufacturer'):
        value=clean(hint.get(key,''))
        if value:result[key]=value
    host=local_host(hint.get('host',''),network,server)
    if host:result['host']=host
    mac=hint.get('mac','')
    if isinstance(mac,str) and re.fullmatch(r'(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}',mac):
        result['mac']=mac.replace('-',':').upper()
    identity=hint.get('device_id','')
    if isinstance(identity,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}',identity):result['device_id']=identity
    return result

def probe(message,modern=False):
    discovery=DISCOVERY_11 if modern else DISCOVERY
    address='http://www.w3.org/2005/08/addressing' if modern else ADDRESS
    return (f'<s:Envelope xmlns:s="{SOAP}" xmlns:a="{address}" xmlns:d="{discovery}" '
            'xmlns:dn="http://www.onvif.org/ver10/network/wsdl"><s:Header>'
            f'<a:MessageID>{message}</a:MessageID><a:To>'+('urn:docs-oasis-open-org:ws-dd:ns:discovery:2009:01' if modern else 'urn:schemas-xmlsoap-org:ws:2005:04:discovery')+'</a:To>'
            f'<a:Action>{discovery}/Probe</a:Action></s:Header><s:Body>'
            '<d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe>'
            '</s:Body></s:Envelope>').encode('utf-8')

def endpoint_port(value,host):
    try:
        url=urlsplit(value)
        if url.scheme!='http' or url.hostname!=host or url.username or url.password or url.query or url.fragment:
            return None
        if not url.path.startswith('/onvif/') or len(url.path)>180 or '%' in url.path or '..' in url.path:
            return None
        port=url.port if url.port is not None else 80
        return port if 1<=port<=65535 else None
    except ValueError:return None

def vendor(text):
    text=text.lower()
    return 'tapo' if 'tapo' in text or 'tp-link' in text or 'tplink' in text else 'hikvision' if 'hikvision' in text or 'ezviz' in text else 'generic'

def suggestion(host,*,model='',manufacturer='',name='',onvif_port='',protocols=(),configured=False):
    # Tapo firmware reports hardware "C310" with no manufacturer and the brand only
    # in the ONVIF name scope ("Tapo C310"): the name is a fallback hint, never an override.
    provider=vendor(model+' '+manufacturer)
    if provider=='generic' and name:provider=vendor(name)
    return {'host':host,'port':'554','onvif_port':str(onvif_port or (2020 if provider=='tapo' else 80)),
            'model':clean(model),'label':clean(model) or 'Telecamera '+host,
            'manufacturer':clean(manufacturer),'provider':provider,'protocols':list(protocols),
            'configured':bool(configured),'authentication_required':True,
            'paths':'/stream1' if provider=='tapo' else '',
            'low_quality_path':'/stream2' if provider=='tapo' else ''}

def parse_reply(data,peer,config,messages):
    """No XAddr is fetched. A forged or foreign endpoint cannot cause SSRF."""
    network,server=policy(config);host=local_host(peer,network,server)
    if not host or len(data)>32768:return []
    try:
        text=data.decode('utf-8')
        if '\x00' in text or '<!' in text:return []
        root=ET.fromstring(text)
    except (UnicodeError,ET.ParseError):return []
    if root.tag!='{'+SOAP+'}Envelope' or len(list(root.iter()))>512:return []
    related=root.findtext('.//{*}RelatesTo')
    if related not in messages:return []
    result=[]
    for match in root.findall('.//{*}ProbeMatch')[:MAX_RESULTS]:
        if match.tag not in ('{'+DISCOVERY+'}ProbeMatch','{'+DISCOVERY_11+'}ProbeMatch'):continue
        types=(match.findtext('{*}Types') or '').split()
        if not any(value.rsplit(':',1)[-1]=='NetworkVideoTransmitter' for value in types):continue
        ports=[port for value in (match.findtext('{*}XAddrs') or '').split()[:8] if (port:=endpoint_port(value,host))]
        if not ports:continue
        model='';manufacturer='';name=''
        for value in (match.findtext('{*}Scopes') or '').split()[:32]:
            if value.startswith('onvif://www.onvif.org/hardware/'):model=clean(unquote(value.split('/hardware/',1)[1]))
            if value.startswith('onvif://www.onvif.org/name/'):name=clean(unquote(value.split('/name/',1)[1]))
            if value.startswith('onvif://www.onvif.org/manufacturer/'):manufacturer=clean(unquote(value.split('/manufacturer/',1)[1]))
        if model.casefold() in ('','ipc','ip camera','ip_camera','network camera','camera') and name:model=name
        item=suggestion(host,model=model,manufacturer=manufacturer,name=name,onvif_port=ports[0],protocols=['onvif'])
        if name:item['label']=name
        item['_onvif_rank']=3;item['_identity_rank']=2
        result.append(item)
    return result

def sadp_probe(message):
    """The read-only SADP inquiry. Owner cameras echo the identifier in every reply."""
    return ('<?xml version="1.0" encoding="utf-8"?><Probe><Uuid>'+message+'</Uuid>'
            '<Types>inquiry</Types></Probe>').encode('utf-8')

SADP_FIELDS=frozenset(('Uuid','Types','DeviceType','DeviceDescription','DeviceSN','CommandPort','HttpPort','MAC',
    'IPv4Address','IPv4SubnetMask','IPv4Gateway','IPv6Address','IPv6Gateway','IPv6MaskLen','DHCP',
    'AnalogChannelNum','DigitalChannelNum','SoftwareVersion','DSPVersion','BootTime','Encrypt','ResetAbility',
    'DiskNumber','Activated','PasswordResetAbility','PasswordResetModeSecond','PasswordResetModeThird',
    'DetailOEMCode','OEMInfo','SupportSecurityQuestion','SupportHCPlatform','HCPlatformEnable',
    'IsModifyVerificationCode','Salt','DeviceLock','SDKServerStatus','SDKOverTLSServerStatus','SDKOverTLSPort',
    'SupportMailBox','supportEzvizUnbind','EZVIZCode','LinkAbility','HttpsPort','SupportIPv6'))
SADP_TAGS={name.casefold():name for name in SADP_FIELDS}

def sadp_port(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]{1,5}',value):return None
    number=int(value)
    return number if 1<=number<=65535 else None

def parse_sadp(data,peer,config,messages):
    """A SADP ProbeMatch from the camera itself: address from the UDP source, never from the XML.

    The reply must echo this scan's identifier and declare the same IPv4 address
    as its source. Unknown tags are ignored; salt, lock and reset fields are
    never returned or acted on.
    """
    network,server=policy(config);host=local_host(peer,network,server)
    if not host or not data or len(data)>8192:return None
    try:
        text=data.decode('utf-8')
        if '\x00' in text or '<!' in text or '&' in text:return None
        root=ET.fromstring(text)
    except (UnicodeError,ET.ParseError,ValueError):return None
    if root.tag!='ProbeMatch' or len(root)>96 or root.attrib or any(len(node) or node.attrib for node in root):return None
    values={}
    for node in root:
        name=SADP_TAGS.get(str(node.tag).casefold())
        if not name:continue
        if name in values:return None
        value=(node.text or '').strip()
        if len(value)>128:return None
        values[name]=value
    if values.get('Uuid') not in messages or values.get('Types','').lower()!='inquiry':return None
    if values.get('IPv4Address')!=host:return None
    model=clean(values.get('DeviceDescription',''),64)
    serial=values.get('DeviceSN','')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,79}',serial):serial=''
    if model and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._()/ +-]{0,63}',model):model=''
    manufacturer='EZVIZ' if model.upper().startswith('CS-') or values.get('EZVIZCode','').lower()=='true' else 'Hikvision'
    item=suggestion(host,model=model,manufacturer=manufacturer,protocols=['sadp'])
    item['provider']='hikvision';item['_onvif_rank']=0;item['_identity_rank']=3
    mac=values.get('MAC','')
    if re.fullmatch(r'(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}',mac):item['mac']=mac.replace('-',':').upper()
    if serial:item['serial']=serial
    firmware=clean(values.get('SoftwareVersion',''),48)
    if re.fullmatch(r'[Vv]?[0-9][0-9A-Za-z. _-]{0,47}',firmware):item['firmware']=firmware
    ports={}
    for key,name in (('command','CommandPort'),('http','HttpPort'),('sdk_tls','SDKOverTLSPort'),('https','HttpsPort')):
        port=sadp_port(values.get(name))
        if port:ports[key]=port
    if ports:item['ports']=ports
    lenses=values.get('DigitalChannelNum','')
    if re.fullmatch(r'[1-4]',lenses):item['lenses']=int(lenses)
    for key,name in (('activated','Activated'),('sdk_service','SDKServerStatus')):
        flag=values.get(name,'').lower()
        if flag in ('true','false'):item[key]=flag=='true'
    return item

IDENTITY=('model','manufacturer','provider','paths','low_quality_path')
DETAILS=('mac','serial','firmware','lenses','activated','sdk_service')

def merge(old,new):
    """One row per device: identity from the strongest source, details from all of them."""
    strong,weak=(new,old) if new.get('_identity_rank',0)>old.get('_identity_rank',0) else (old,new)
    item=dict(strong)
    if weak.get('model') and not strong.get('model'):
        for key in IDENTITY:item[key]=weak[key]
    for key in DETAILS:
        if key not in item and key in weak:item[key]=weak[key]
    item['label']=strong.get('label','')
    # A user-facing ONVIF name beats a model-number label from SADP or TCP.
    for source in (old,new):
        if 'onvif' in source['protocols'] and source.get('label') and source['label']!=item.get('model'):item['label']=source['label']
    if (not item['label'] or item['label'].startswith('Telecamera ')) and item.get('model'):item['label']=item['model']
    ports={**weak.get('ports',{}),**strong.get('ports',{})}
    if ports:item['ports']=ports
    onvif=old if old.get('_onvif_rank',0)>=new.get('_onvif_rank',0) else new
    if onvif.get('_onvif_rank',0):item['onvif_port']=onvif['onvif_port']
    item['_onvif_rank']=max(old.get('_onvif_rank',0),new.get('_onvif_rank',0))
    item['_identity_rank']=max(old.get('_identity_rank',0),new.get('_identity_rank',0))
    item['protocols']=sorted(set(old['protocols'])|set(new['protocols']))
    return item

def public_item(item):
    return {key:value for key,value in item.items() if not key.startswith('_')}

def sadp_sockets(server):
    """Sender bound to the server address plus, if the port can be shared, the group listener.

    Most owner cameras answer to the group, some to the sender port: both are read.
    """
    sender=socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP);sockets=[sender]
    try:
        sender.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,1)
        sender.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,socket.inet_aton(str(server)))
        sender.bind((str(server),0));sender.setblocking(False)
    except OSError:
        sender.close();raise
    group=socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP)
    try:
        group.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        group.bind(('',SADP_PORT))
        group.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,socket.inet_aton(SADP_GROUP)+socket.inet_aton(str(server)))
        group.setblocking(False);sockets.append(group)
    except OSError:group.close()
    return sockets

async def discover(config,rows,*,tcp_scan=False,stop=None):
    if type(tcp_scan) is not bool:raise DiscoveryError('Scelta della ricerca non valida.')
    network,server=policy(config)
    if tcp_scan and network.num_addresses-2>MAX_TARGETS:
        raise DiscoveryError('La ricerca TCP richiede una rete del server con al massimo 254 indirizzi.')
    stop=stop or asyncio.Event();loop=asyncio.get_running_loop();deadline=time.monotonic()+9
    result={};truncated=False;known={row.get('host') for row in rows.values()};messages={'urn:uuid:'+str(uuid.uuid4()) for _ in range(2)}
    sadp_messages={str(uuid.uuid4()).upper()}
    def add(item):
        nonlocal truncated
        host=item['host'];item['configured']=host in known
        item.setdefault('_onvif_rank',2 if item['onvif_port']=='2020' and 'onvif_candidate' in item['protocols'] else 0)
        item.setdefault('_identity_rank',1)
        if host in result:result[host]=merge(result[host],item);return
        if len(result)>=MAX_RESULTS:truncated=True;return
        result[host]=item
    sockets=[];listeners=[];probes=[];failures=0;packets=0
    async def receive(sock,parser,until):
        nonlocal packets,truncated
        while not stop.is_set() and time.monotonic()<until and packets<MAX_PACKETS:
            try:data,peer=await asyncio.wait_for(loop.sock_recvfrom(sock,65536),min(.2,max(.001,until-time.monotonic())))
            except TimeoutError:continue
            except OSError:return
            packets+=1
            parsed=parser(data,peer[0])
            for item in parsed if isinstance(parsed,list) else [parsed] if parsed else []:add(item)
        if packets>=MAX_PACKETS:truncated=True
    try:
        try:
            sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP);sockets.append(sock)
            sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,1)
            sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,socket.inet_aton(str(server)))
            sock.bind((str(server),0));sock.setblocking(False)
            for index,message in enumerate(sorted(messages)):
                probes.append((sock,probe(message,index==1),('239.255.255.250',3702)))
                await loop.sock_sendto(*probes[-1])
            listeners.append((sock,lambda data,peer:parse_reply(data,peer,config,messages)))
        except OSError:failures+=1
        try:
            group=sadp_sockets(server);sockets.extend(group)
            for message in sorted(sadp_messages):
                probes.append((group[0],sadp_probe(message),(SADP_GROUP,SADP_PORT)))
                await loop.sock_sendto(*probes[-1])
            for sock in group:listeners.append((sock,lambda data,peer:parse_sadp(data,peer,config,sadp_messages)))
        except OSError:failures+=1
        if failures==2 and not tcp_scan:raise DiscoveryError('Ricerca ONVIF e SADP non disponibile sulla rete del server.')
        started=time.monotonic();until=min(deadline,started+(2 if tcp_scan else 3.5))
        async def repeat():
            # UDP multicast is lossy and some cameras answer only a later probe:
            # two identical repeats, as SADP tools and WS-Discovery do.
            for offset in (1,2):
                while not stop.is_set() and time.monotonic()<min(until,started+offset):await asyncio.sleep(.05)
                if stop.is_set() or time.monotonic()>=until:return
                for sock,payload,target in probes:
                    try:await loop.sock_sendto(sock,payload,target)
                    except OSError:pass
        await asyncio.gather(repeat(),*(receive(sock,parser,until) for sock,parser in listeners))
    finally:
        for sock in sockets:sock.close()
    if tcp_scan and not stop.is_set():
        queue=asyncio.Queue()
        for host in network.hosts():
            if host!=server:
                for port in (554,2020):queue.put_nowait((str(host),port))
        async def worker():
            nonlocal truncated
            while not stop.is_set() and time.monotonic()<deadline:
                try:host,port=queue.get_nowait()
                except asyncio.QueueEmpty:return
                connection=socket.socket(socket.AF_INET,socket.SOCK_STREAM);connection.setblocking(False)
                try:
                    connection.bind((str(server),0))
                    await asyncio.wait_for(loop.sock_connect(connection,(host,port)),min(.2,max(.001,deadline-time.monotonic())))
                    add(suggestion(host,onvif_port=2020 if port==2020 else '',protocols=['rtsp_candidate' if port==554 else 'onvif_candidate']))
                    if port==2020:await ask(host)
                except (OSError,TimeoutError):pass
                finally:connection.close();queue.task_done()
            if not queue.empty():truncated=True
        # Some Tapo firmware (field: C100) never answers multicast WS-Discovery but does
        # answer the same probe sent by unicast. Ask only LAN hosts that just accepted
        # TCP 2020, on UDP 3702, within the same overall deadline.
        unicast=None;probed=set();last=[0.0]
        try:
            unicast=socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP)
            unicast.bind((str(server),0));unicast.setblocking(False)
        except OSError:
            if unicast:unicast.close()
            unicast=None
        async def ask(host):
            if unicast is None or host in probed or len(probed)>=MAX_RESULTS:return
            probed.add(host);last[0]=time.monotonic()
            for index,message in enumerate(sorted(messages)):
                try:await loop.sock_sendto(unicast,probe(message,index==1),(host,3702))
                except OSError:pass
        listener=asyncio.ensure_future(receive(unicast,lambda data,peer:parse_reply(data,peer,config,messages),deadline)) if unicast else None
        try:
            await asyncio.gather(*(worker() for _ in range(16)))
            if listener:
                grace=min(deadline,last[0]+1.2)
                while not stop.is_set() and not listener.done() and time.monotonic()<grace:await asyncio.sleep(.05)
        finally:
            if listener:
                listener.cancel()
                try:await listener
                except asyncio.CancelledError:pass
            if unicast:unicast.close()
    return {'state':'cancelled' if stop.is_set() else 'ready','items':[public_item(result[host]) for host in sorted(result,key=ipaddress.IPv4Address)],
            'truncated':truncated,'message':'Ricerca interrotta.' if stop.is_set() else 'Risultati da verificare. Scegli la telecamera e inserisci il suo account locale, oppure leggi la foto del suo QR.'}

class Controller:
    """One scan at a time and 30-second cooldown; no disk state or automatic job."""
    def __init__(self):self.stop=None;self.started=None;self.active=False
    async def scan(self,config,rows,tcp_scan=False):
        now=time.monotonic()
        if self.active or self.started is not None and now-self.started<30:
            raise DiscoveryBusy('Ricerca gia avviata: attendere 30 secondi prima di riprovare.')
        self.active=True;self.started=now;self.stop=asyncio.Event()
        try:return await discover(config,rows,tcp_scan=tcp_scan,stop=self.stop)
        finally:self.active=False
    def cancel(self):
        if self.stop:self.stop.set()
        return {'state':'cancelled','items':[],'truncated':False,'message':'Interruzione richiesta.'}
