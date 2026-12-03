# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Autoconfigurazione guidata di una telecamera trovata nella LAN: solo letture, nessun salvataggio.

Con l'account locale inserito dall'amministratore il server prova, in quest'ordine,
il login nativo sulla porta 8000, ONVIF e RTSP, e propone modello, tipo, porte,
obiettivi, percorsi principale/secondario, funzioni dichiarate e un nome. La
proposta torna al browser con un'anteprima: il salvataggio resta la normale
richiesta "Salva telecamera", dopo la conferma esplicita dell'utente.

Regole:
- destinazione solo nella LAN configurata, mai il server, mai URL forniti dal dispositivo
  verso altri host o porte (stessi controlli di camera_onvif e camera_snapshot);
- nessuna scrittura sulla telecamera: login, GET nativi, ONVIF Get*, RTSP DESCRIBE,
  istantanea JPEG;
- dopo un rifiuto delle credenziali ci si ferma: altri tentativi con la stessa password
  avvicinerebbero il blocco dell'account sulla telecamera;
- la password non compare mai nella risposta, nei messaggi o nei log.
"""
import asyncio
import base64
import ipaddress
import re
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.parse import urlsplit
from localcamhub_app.cameras import camera_discovery
from localcamhub_app.cameras import ip_cameras

PATH_RE=re.compile(r'/[A-Za-z0-9_./?=&%+-]{1,180}')
BUDGET=40
MAX_PREVIEW=400*1024

class AutoconfigError(Exception):
    """Errore mostrato così com'è: kind guida l'interfaccia, il testo è già in italiano."""
    def __init__(self,kind,message):super().__init__(message);self.kind=kind

class Busy(AutoconfigError):
    def __init__(self):super().__init__('busy','Rilevamento già in corso: attendere il termine prima di riprovare.')

MESSAGES={
    'credentials':'Credenziali rifiutate dalla telecamera: controlla utente e password dell’account locale. Per non bloccare l’account non sono stati fatti altri tentativi.',
    'locked':'Credenziali già rifiutate tre volte negli ultimi 30 minuti: per non far bloccare l’account della telecamera il server sospende le prove su questo indirizzo. Controlla la password e riprova più tardi.',
    'interrupted':'La telecamera ha interrotto l’accesso dopo la richiesta di login: succede quando l’account è bloccato per troppi tentativi errati o per un disturbo di rete. Attendi qualche minuto senza riprovare, controlla la password e ripeti.',
    'closed':'La telecamera è raggiungibile ma le porte video e di controllo sono chiuse. Attiva RTSP/ONVIF o il servizio locale nell’app del produttore, poi riprova.',
    'unreachable':'Telecamera non raggiungibile all’indirizzo indicato: verifica che sia accesa e nella stessa rete del server.',
    'cancelled':'Rilevamento interrotto.',
}

def validate(body,config,rows):
    """Valida la richiesta prima di qualsiasi connessione. Restituisce la riga di lavoro."""
    if not isinstance(body,dict) or set(body)-{'host','username','password','id','provider','onvif_port','port','label'}:
        raise AutoconfigError('invalid','Richiesta di rilevamento non valida.')
    network,server=camera_discovery.policy(config)
    host=camera_discovery.local_host(body.get('host',''),network,server)
    if not host:raise AutoconfigError('invalid','Indirizzo IP fuori dalla rete locale del server.')
    values={}
    for key,limit in (('username',48),('password',256),('id',48),('provider',16),('label',100)):
        value=body.get(key,'')
        if not isinstance(value,str) or len(value)>limit or any(char in value for char in '\r\n\x00'):
            raise AutoconfigError('invalid','Dati di accesso non validi.')
        values[key]=value
    if values['provider'] not in ('','hikvision','tapo','generic'):raise AutoconfigError('invalid','Tipo telecamera non valido.')
    ports={}
    for key in ('onvif_port','port'):
        value=body.get(key,'')
        if value in ('',None):continue
        try:
            number=int(value)
            if str(value).strip()!=str(number) or not 1<=number<=65535:raise ValueError()
        except (TypeError,ValueError):raise AutoconfigError('invalid','Porta non valida.') from None
        ports[key]=number
    existing=''
    if values['id']:
        if not ip_cameras.ID_RE.fullmatch(values['id']) or values['id'] not in rows:raise AutoconfigError('invalid','Telecamera configurata non trovata: ricaricare l’elenco.')
        existing=values['id']
        saved=rows[existing]
        # La password salvata si riusa solo per lo stesso indirizzo, mai verso un altro host.
        if not values['password']:
            if saved.get('host')!=host:raise AutoconfigError('invalid','Per un indirizzo diverso inserisci di nuovo la password.')
            values['password']=saved.get('password','')
        values['username']=values['username'] or saved.get('username','')
    if not values['username'] or not values['password']:
        raise AutoconfigError('invalid','Inserisci utente e password dell’account locale della telecamera.')
    return {'host':host,'server':str(server),'username':values['username'],'password':values['password'],
            'provider_hint':values['provider'],'onvif_hint':ports.get('onvif_port'),'rtsp_hint':ports.get('port'),
            'label_hint':camera_discovery.clean(values['label']),'existing':existing}

def tcp_open(host,port,server,timeout=1.5):
    """Solo connect/close, legato all'indirizzo del server come la ricerca."""
    connection=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    try:
        connection.settimeout(timeout)
        try:connection.bind((server,0))
        except OSError:pass  # Sul PC di prova l'IP del server può mancare: connessione normale.
        connection.connect((host,port));return True
    except OSError:return False
    finally:connection.close()

def short_model(model):
    """CS-C6N-R200-1Q5WFL -> C6N; modelli generici restano interi ma brevi."""
    model=camera_discovery.clean(model,64)
    match=re.match(r'(?i)^CS-([A-Z0-9]+)-',model)
    if match:return match.group(1).upper()
    match=re.match(r'(?i)^(?:tapo[ _-]?)?(C\d{3}[A-Z]?)\b',model)
    if match and 'tapo' in model.lower():return match.group(1).upper()
    return model[:32]

def brand(provider,manufacturer,model):
    text=(manufacturer+' '+model).lower()
    if provider=='tapo':return 'Tapo'
    if 'ezviz' in text or model.upper().startswith('CS-'):return 'EZVIZ'
    if provider=='hikvision' or 'hikvision' in text:return 'Hikvision'
    return camera_discovery.clean(manufacturer,24) or 'Telecamera'

def propose_label(provider,manufacturer,model,host,labels,hint=''):
    labels={label.casefold() for label in labels}
    generic=('',  'ipc','ip camera','camera','network camera')
    base=hint if hint and hint.casefold() not in generic and hint!=model else (brand(provider,manufacturer,model)+' '+short_model(model)).strip()
    base=base[:80] or 'Telecamera'
    if base.casefold() not in labels:return base
    candidate=base+' · '+host.rsplit('.',1)[-1]
    index=2
    while candidate.casefold() in labels and index<100:candidate=base+' '+str(index);index+=1
    return candidate[:100]

def stream_path(url,host,port):
    """Percorso RTSP da GetStreamUri: stesso host, porta attesa, niente credenziali."""
    try:
        value=urlsplit(url)
        if value.scheme!='rtsp' or value.hostname!=host or value.username or value.password or value.fragment:return None,None
        actual=value.port or 554
        path=value.path+('?'+value.query if value.query else '')
        # I parametri ONVIF di Hikvision non servono al flusso e cambierebbero il percorso salvato.
        if re.fullmatch(r'/Streaming/Channels/\d{3}',value.path):path=value.path
        if not PATH_RE.fullmatch(path) or '..' in path:return None,None
        return path,actual
    except ValueError:return None,None

def native_probe(work,deadline,stop):
    """Login nativo, poi solo GET: modello, firmware, obiettivi, microSD e capacità dichiarate."""
    from localcamhub_app.cameras.hikvision import camera_native as native
    from localcamhub_app.cameras.hikvision import camera_native_errors as errors
    from localcamhub_app.cameras.hikvision.camera_native_diagnostics import Diagnostics
    from localcamhub_app.cameras.hikvision.camera_native_network import Network
    from localcamhub_app.cameras.hikvision import camera_native_stdxml as stdxml
    row={'host':work['host'],'username':work['username'],'password':work['password']}
    result={'ok':False}
    try:session=native.Session(row,deadline=min(deadline,time.monotonic()+20),stop=stop).login()
    except native.NativeError as error:
        outcome=errors.native_outcome(error)
        if outcome==errors.AUTH_FAILED:raise AutoconfigError('credentials',MESSAGES['credentials']) from None
        if outcome==errors.CANCELLED:raise AutoconfigError('cancelled',MESSAGES['cancelled']) from None
        if outcome==errors.CONNECTION_UNAVAILABLE:return {'ok':False,'reason':'closed'}
        if outcome==errors.UNSUPPORTED_LENSES:return {'ok':False,'reason':'lenses'}
        # Il protocollo nativo non distingue un blocco dell'account da un guasto di rete
        # (vedi camera_native_errors.login_error): nessuna ripetizione automatica.
        raise AutoconfigError('interrupted',MESSAGES['interrupted']) from None
    try:
        result={'ok':True,'first':session.first,'lenses':session.count}
        try:
            info=Diagnostics(session).device_info()
            result.update(model=info['model'],firmware=info['firmware_version'] or '',build=info['firmware_build_date'] or '')
        except Exception:pass
        try:
            disks=Diagnostics(session).disks()
            states=[disk['state'] for disk in disks['disks']]
            result['microsd']='present' if any(state=='normal' for state in states) else 'problem' if states else 'absent'
            result['microsd_detail']=next((state for state in states if state!='normal'),'normal' if states else 'absent')
        except Exception:pass
        try:
            flags=Network(session).capabilities('basic')['flags']
            result['flags']={key:value for key,value in flags.items() if key in ('SDSupport','PtzSupport','AudioInNum','AudioOutNum','AudioTalkNum','MotionDetectAlarmSupport','SubStreamSupport','RtspSupport')}
        except Exception:pass
        try:result['services']=stdxml.read(session,'services')
        except Exception:pass
        return result
    finally:session.close()

def onvif_probe(work,port,deadline):
    """GetDeviceInformation, profili e URI dei flussi. Fault di autenticazione = credenziali."""
    from localcamhub_app.cameras.camera_onvif import Onvif
    from localcamhub_app.cameras.sd_recordings import RecordingError,RetryableRecordingError
    row={'host':work['host'],'username':work['username'],'password':work['password'],'onvif_port':str(port)}
    device=Onvif(row)
    try:device.discover()
    except RetryableRecordingError:return {'ok':False,'reason':'unreachable'}
    except RecordingError:return {'ok':False,'reason':'refused'}
    result={'ok':True,'port':port,'device':device,'ptz_service':'ptz' in device.paths,'sources':[]}
    try:
        info=device.call('device','GetDeviceInformation')
        for key,name in (('manufacturer','Manufacturer'),('model','Model'),('firmware','FirmwareVersion'),('serial','SerialNumber')):
            result[key]=camera_discovery.clean(info.findtext('.//{*}'+name) or '',64)
    except RecordingError:pass
    try:profiles=device.call('media','GetProfiles').findall('.//{*}Profiles')[:16]
    except RecordingError:profiles=[]
    sources={}
    for profile in profiles:
        if time.monotonic()>deadline:break
        token=profile.get('token');source=profile.findtext('{*}VideoSourceConfiguration/{*}SourceToken')
        encoder=profile.find('{*}VideoEncoderConfiguration')
        if not token or not source or encoder is None:continue
        try:pixels=int(encoder.findtext('{*}Resolution/{*}Width') or 0)*int(encoder.findtext('{*}Resolution/{*}Height') or 0)
        except ValueError:pixels=0
        entry=sources.setdefault(source,{'profiles':[],'ptz':False,'audio':False})
        entry['ptz']|=profile.find('{*}PTZConfiguration') is not None
        entry['audio']|=profile.find('{*}AudioEncoderConfiguration') is not None or profile.find('{*}AudioSourceConfiguration') is not None
        try:
            uri=device.call('media','GetStreamUri','<t:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></t:StreamSetup>'+device.token({'token':token})).findtext('.//{*}Uri')
        except RecordingError:uri=''
        path,rtsp_port=stream_path(uri or '',work['host'],None)
        if path:entry['profiles'].append({'pixels':pixels,'path':path,'port':rtsp_port})
    for entry in list(sources.values())[:4]:
        streams=sorted({p['path']:p for p in entry['profiles']}.values(),key=lambda p:-p['pixels'])
        if not streams:continue
        result['sources'].append({'main':streams[0]['path'],'sub':streams[-1]['path'] if len(streams)>1 else '',
                                  'port':streams[0]['port'],'ptz':entry['ptz'],'audio':entry['audio']})
    return result

def rtsp_plan(provider,native,onvif):
    """Percorsi candidati per obiettivo: prima la regola del produttore, poi quanto dichiarato da ONVIF."""
    if native.get('ok'):
        first=native['first'];count=native['lenses']
        return [{'main':f'/Streaming/Channels/{first+index}01','sub':f'/Streaming/Channels/{first+index}02'} for index in range(count)]
    if onvif.get('sources'):
        return [{'main':item['main'],'sub':item['sub']} for item in onvif['sources']]
    if provider=='tapo':return [{'main':'/stream1','sub':'/stream2'}]
    if provider=='hikvision':return [{'main':'/Streaming/Channels/101','sub':'/Streaming/Channels/102'}]
    return []

async def verify_streams(work,port,plan):
    """Un DESCRIBE per percorso; un 401 interrompe subito, come la prova manuale."""
    row={'host':work['host'],'port':str(port),'username':work['username'],'password':work['password']}
    streams=[]
    for index,item in enumerate(plan,1):
        entry={'lens':index,'main':item['main'],'sub':item.get('sub') or '','main_ok':False,'sub_ok':False,'codecs':[]}
        for key in ('main','sub'):
            if not entry[key]:continue
            result=await ip_cameras.describe(row,entry[key])
            if not result['ok'] and result['message']=='Credenziali rifiutate.':raise AutoconfigError('credentials',MESSAGES['credentials'])
            entry[key+'_ok']=result['ok']
            for codec in result.get('codecs',[]):
                if codec not in entry['codecs']:entry['codecs'].append(codec)
        streams.append(entry)
    return streams

def preview_jpeg(data,width=480):
    """Miniatura ridotta: l'anteprima non deve trasportare l'immagine a piena risoluzione."""
    from PIL import Image
    from localcamhub_app.cameras.camera_snapshot import jpeg
    jpeg(data)
    with Image.open(BytesIO(data)) as image:
        image=image.convert('RGB');image.thumbnail((width,width))
        output=BytesIO();image.save(output,'JPEG',quality=70)
    value=output.getvalue()
    if len(value)>MAX_PREVIEW:raise ValueError()
    return 'data:image/jpeg;base64,'+base64.b64encode(value).decode('ascii')

def onvif_snapshot(work,onvif,lens):
    from localcamhub_app.cameras.camera_snapshot import capture
    row={'host':work['host'],'username':work['username'],'password':work['password'],'onvif_port':str(onvif['port'])}
    return capture(row,lens,_device=onvif['device'])

def ffmpeg_snapshot(work,port,path,binary,deadline):
    """Un solo fotogramma dal flusso secondario, su stdout; nessun file e nessun log."""
    url=ip_cameras.source_url({'row':{'host':work['host'],'port':str(port),'username':work['username'],'password':work['password']},'path':path})
    args=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-rtsp_transport','tcp','-timeout','8000000',
          '-i',url,'-map','0:v:0','-an','-frames:v','1','-vf','scale=w=min(960\\,iw):h=-2','-c:v','mjpeg','-q:v','4','-f','image2pipe','pipe:1']
    try:
        completed=subprocess.run(args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                 timeout=max(1,min(12,deadline-time.monotonic())),creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except (OSError,subprocess.TimeoutExpired):return b''
    return completed.stdout[:5*1024**2] if completed.returncode==0 else b''

def snapshots(work,onvif,port,streams,ffmpeg,deadline):
    result=[]
    for entry in streams:
        if time.monotonic()>deadline-3:break
        data=b''
        if onvif.get('ok'):
            try:data=onvif_snapshot(work,onvif,entry['lens'])
            except Exception:data=b''
        if not data and ffmpeg and (entry['sub_ok'] or entry['main_ok']):
            data=ffmpeg_snapshot(work,port,entry['sub'] if entry['sub_ok'] else entry['main'],ffmpeg,deadline)
        try:result.append({'lens':entry['lens'],'image':preview_jpeg(data)} if data else {'lens':entry['lens'],'image':''})
        except Exception:result.append({'lens':entry['lens'],'image':''})
    return result

def declared(value):
    if value is None:return 'unknown'
    return 'yes' if value else 'no'

def capability_summary(native,onvif):
    flags=native.get('flags',{})
    def flag(name):
        if name not in flags:return None
        text=str(flags[name]).lower()
        return text=='true' or text.isdigit() and int(text)>0
    sources=onvif.get('sources',[])
    ptz=flag('PtzSupport')
    if ptz is None and onvif.get('ok'):ptz=bool(onvif.get('ptz_service') and any(item['ptz'] for item in sources))
    audio=flag('AudioInNum')
    if audio is None and sources:audio=any(item['audio'] for item in sources)
    microsd=native.get('microsd')
    if microsd is None:
        sd=flag('SDSupport');microsd='unknown' if sd is None else 'supported' if sd else 'absent'
    return {'microsd':microsd,'motion':declared(flag('MotionDetectAlarmSupport')),'ptz':declared(ptz),'audio':declared(audio),
            'talk':declared(flag('AudioTalkNum'))}

def note(lenses,capabilities):
    parts=['Aggiunta guidata: '+(f'{lenses} obiettivi' if lenses>1 else '1 obiettivo')]
    if capabilities['microsd']=='present':parts.append('microSD')
    if capabilities['ptz']=='yes':parts.append('PTZ')
    if capabilities['audio']=='yes':parts.append('audio')
    return ' · '.join(parts)[:256]

def collect(work,rows,*,ffmpeg=None,stop=None):
    """Sequenza bloccante, eseguita in un thread; ogni passo controlla stop e scadenza."""
    stop=stop or threading.Event();deadline=time.monotonic()+BUDGET
    def check():
        if stop.is_set():raise AutoconfigError('cancelled',MESSAGES['cancelled'])
    host=work['host'];server=work['server'];checks=[]
    rtsp_port=work['rtsp_hint'] or 554
    onvif_ports=list(dict.fromkeys([port for port in (work['onvif_hint'],80,2020) if port and port!=8000]))
    candidates=list(dict.fromkeys([8000,rtsp_port,*onvif_ports,443,8443]))
    with ThreadPoolExecutor(len(candidates)) as pool:
        open_ports=dict(zip(candidates,pool.map(lambda port:tcp_open(host,port,server),candidates)))
    check()
    if not any(open_ports[port] for port in candidates if port not in (443,8443)):
        if open_ports[443] or open_ports[8443]:raise AutoconfigError('closed',MESSAGES['closed'])
        raise AutoconfigError('unreachable',MESSAGES['unreachable'])
    native={'ok':False}
    if open_ports[8000] and work['provider_hint'] in ('','hikvision'):
        native=native_probe(work,deadline,stop)
        checks.append({'name':'Accesso nativo (porta 8000)','ok':native['ok'],'message':'Accesso confermato.' if native['ok'] else 'Non disponibile.'})
    elif not open_ports[8000]:checks.append({'name':'Accesso nativo (porta 8000)','ok':False,'message':'Porta chiusa.'})
    check()
    onvif={'ok':False}
    for port in onvif_ports:
        if not open_ports.get(port) or time.monotonic()>deadline-10:continue
        onvif=onvif_probe(work,port,deadline)
        if onvif['ok']:break
        # Un rifiuto non si ripete su un'altra porta: ogni tentativo errato conta per il blocco dell'account.
        if onvif.get('reason')=='refused':break
    checks.append({'name':'ONVIF'+(f' (porta {onvif["port"]})' if onvif.get('ok') else ''),'ok':onvif['ok'],
                   'message':'Profili letti.' if onvif['ok'] else 'Servizio non attivo o accesso rifiutato.' if onvif.get('reason')=='refused' else 'Non disponibile.'})
    check()
    manufacturer=onvif.get('manufacturer','')
    model=native.get('model') or onvif.get('model','')
    provider=work['provider_hint']
    if native.get('ok'):provider='hikvision'
    elif not provider:
        text=(manufacturer+' '+model).lower()
        provider='tapo' if 'tapo' in text or 'tp-link' in text or 'tplink' in text else 'hikvision' if 'hikvision' in text or 'ezviz' in text else 'generic'
    if onvif.get('sources') and onvif['sources'][0].get('port'):rtsp_port=work['rtsp_hint'] or onvif['sources'][0]['port']
    if rtsp_port not in open_ports:open_ports[rtsp_port]=tcp_open(host,rtsp_port,server)
    if not open_ports[rtsp_port]:
        raise AutoconfigError('closed',f'Porta video RTSP {rtsp_port} chiusa o dispositivo diverso da una telecamera: verifica l’indirizzo e attiva RTSP nell’app del produttore, poi riprova.')
    if native.get('services',{}).get('rtsp') is False:
        raise AutoconfigError('closed','Il servizio RTSP risulta disattivato nella telecamera: attivalo dall’app del produttore, poi riprova.')
    # Se nessun canale ha confermato l'account, il primo DESCRIBE dirà se le credenziali sono errate.
    plan=rtsp_plan(provider,native,onvif)
    if not plan:raise AutoconfigError('paths','Percorsi video non rilevati: la telecamera non espone i flussi via ONVIF. Inserisci il percorso manualmente.')
    streams=asyncio.run(verify_streams(work,rtsp_port,plan))
    check()
    if not any(entry['main_ok'] or entry['sub_ok'] for entry in streams):
        raise AutoconfigError('paths','La telecamera non ha confermato nessun percorso video: controlla RTSP nell’app del produttore o inserisci il percorso manualmente.')
    checks.append({'name':f'RTSP (porta {rtsp_port})','ok':True,'message':', '.join(sorted({codec for entry in streams for codec in entry['codecs']})) or 'Flusso confermato.'})
    capabilities=capability_summary(native,onvif)
    lenses=len(streams)
    quality='sub' if all(entry['sub_ok'] for entry in streams) else 'main'
    paths=', '.join(entry['sub'] if quality=='sub' or not entry['main_ok'] else entry['main'] for entry in streams)
    images=snapshots(work,onvif,rtsp_port,streams,ffmpeg,deadline)
    check()
    labels=[row.get('label','') for key,row in rows.items() if key!=work['existing']]
    label=rows[work['existing']]['label'] if work['existing'] else propose_label(provider,manufacturer,model,host,labels,work['label_hint'])
    serial=onvif.get('serial','')
    return {'state':'ready','existing':work['existing'],
            'proposal':{'label':label,'host':host,'port':str(rtsp_port),'onvif_port':str(onvif['port'] if onvif.get('ok') else 2020 if provider=='tapo' else 80),
                        'provider':provider,'model':camera_discovery.clean(model,100),'mode':'compatible','paths':paths,
                        'username':work['username'],'enabled':True,'note':note(lenses,capabilities)},
            'quality':quality,'streams':streams,
            'device':{'manufacturer':manufacturer or ('EZVIZ' if model.upper().startswith('CS-') else ''),'model':camera_discovery.clean(model,100),
                      'firmware':native.get('firmware') or onvif.get('firmware',''),'serial':serial,'lenses':lenses},
            'capabilities':capabilities,'checks':checks,'snapshots':images,
            'message':'Configurazione rilevata. Controlla il riepilogo e l’anteprima, poi conferma per salvare.'}

class Controller:
    """Un rilevamento alla volta, annullabile; nessuno stato su disco.

    I rifiuti delle credenziali si contano per indirizzo, solo in memoria: dopo tre
    in 30 minuti il server non prova più quell'indirizzo, così una serie di
    password sbagliate non arriva al blocco dell'account sulla telecamera.
    """
    WINDOW=1800;LIMIT=3
    def __init__(self):self.stop=None;self.active=False;self.rejections={}
    def recent(self,host,now):
        values=[stamp for stamp in self.rejections.get(host,[]) if now-stamp<self.WINDOW]
        if values:self.rejections[host]=values
        else:self.rejections.pop(host,None)
        return values
    async def run(self,body,config,rows,*,ffmpeg=None):
        if self.active:raise Busy()
        work=validate(body,config,rows)
        if len(self.recent(work['host'],time.monotonic()))>=self.LIMIT:
            work['password']='';raise AutoconfigError('locked',MESSAGES['locked'])
        self.active=True;self.stop=threading.Event()
        try:result=await asyncio.to_thread(collect,work,rows,ffmpeg=ffmpeg,stop=self.stop)
        except AutoconfigError as error:
            if error.kind in ('credentials','interrupted'):
                self.rejections.setdefault(work['host'],[]).append(time.monotonic())
                left=self.LIMIT-len(self.recent(work['host'],time.monotonic()))
                if error.kind=='credentials' and left>0:
                    error.args=(str(error)+f' Tentativi ancora consentiti dal server: {left}.',)
                elif left<=0:error.args=(str(error)+' Il server sospende le prove su questo indirizzo per 30 minuti.',)
            raise
        finally:self.active=False;work['password']=''
        self.rejections.pop(work['host'],None)
        return result
    def cancel(self):
        if self.stop:self.stop.set()
        return {'state':'cancelled','message':'Interruzione richiesta.'}
