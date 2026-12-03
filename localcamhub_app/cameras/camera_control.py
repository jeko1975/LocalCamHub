# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Parametri locali Python: schema per modello, scritture parziali e verifica riletta."""
import ctypes as C
import hashlib
import struct
from xml.etree import ElementTree as ET
from localcamhub_app.cameras import camera_backend
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras.camera_onvif import Onvif
# Native settings session with SDK-equivalent messages: per-group default (NATIVE_DEFAULT_GROUPS)
# and run(..., _native_settings=True) for the owner's test tools.
from localcamhub_app.cameras.hikvision.camera_native_control_session import session as settings_session

GROUPS={'image':(1067,1068,152,'Immagine e visione notturna'),'osd':(1002,1003,7752,'Nome, data e sovrimpressioni'),'motion':(1002,1003,7752,'Rilevamento movimento'),'encoding':(1040,1041,116,'Qualità video e audio'),'speaker':(3237,3238,68,'Volume altoparlante'),'recording':(1004,1005,508,'Registrazione sulla microSD')}
# Decisioni del proprietario del 2026-11-27 (image, encoding, speaker, recording) e del
# 2026-11-30 (osd e motion, dopo le scritture native verificate su C6N, H8c e C90 e la prova
# motion sulla C6N 8H8WFL): tutti i gruppi si leggono e si salvano con la libreria nativa, su
# ogni obiettivo. La protezione osd/motion (RELREC_CLEARED_BY_SET1003, controllo dei byte dopo
# il SET) vale su entrambe le vie. Costante di codice: nessuna richiesta HTTP, campo del worker o
# impostazione la cambia (test_native_write_gate.py); l'SDK resta solo con _native_settings=False.
NATIVE_DEFAULT_GROUPS=frozenset(GROUPS)
# Protezione osd/motion del 2026-11-27 (docs/SDK_COVERAGE.md, "Protezione osd/motion 2026-11-27").
# osd e motion condividono la struttura PICCFG_V30 (GET1002/SET1003): ogni salvataggio rimanda
# l'intero blob, quindi dopo il SET si confrontano tutti i byte fuori dai campi modificati.
PICTURE_GROUPS=frozenset({'osd','motion'})
# Modelli su cui la prova fisica ha visto ogni SET1003 spegnere la "registrazione collegata" del
# rilevamento movimento sul canale 1, anche con l'SDK originale (firmware 5.3.9). Confronto esatto
# con row['model'] (configurazione della camera, scritta dall'aggiunta guidata dal modello letto
# dalla camera): un nome breve come "C6N" non basta, la C6N 8H8WFL non ha mostrato il difetto.
RELREC_CLEARED_BY_SET1003=frozenset({'CS-C6N-R200-1Q5WFL'})
CONFIRM_RELREC_LOSS='relrec_loss_confirmation_required'
RELREC_OFF="la camera ha disattivato la registrazione su movimento: riattivala dall'app EZVIZ"
# Byte noti fuori dai campi del pannello: nome, posizione nella vista ABI SDK, byte e maschera sul
# filo GET1002 della via nativa, avviso quando il valore passa da acceso a spento.
KNOWN_OUTSIDE=(('byRelRecordChan[0]',7240,1624,0x01,RELREC_OFF),)
# Byte del filo GET1002 di ogni campo osd/motion (inverso di camera_native_settings.update/view).
PICTURE_WIRE={'name':(4,32),'show_name':(104,4),'name_x':(108,2),'name_y':(110,2),'show_date':(1932,4),
              'date_x':(1936,2),'date_y':(1938,2),'date_format':(1940,1),'week':(1941,1),'style':(1942,1),
              'sensitivity':(1376,1),'enabled':(1377,1),'show_motion':(1378,1),'schedule':(1400,224)}
BITRATES=[0,16,32,48,64,80,96,128,160,192,224,256,320,384,448,512,640,768,896,1024,1280,1536,1792,2048,3072,4096,8192,16384]
FPS={0:'Automatico',1:'1/16 fps',2:'1/8 fps',3:'1/4 fps',4:'1/2 fps',5:'1 fps',6:'2 fps',7:'4 fps',8:'6 fps',9:'8 fps',10:'10 fps',11:'12 fps',12:'16 fps',13:'20 fps',14:'15 fps',17:'25 fps',18:'30 fps',25:'3 fps',26:'5 fps',27:'7 fps',28:'9 fps',31:'24 fps'}

def signatures(lib):
    if getattr(lib,"native_protocol",False):return
    for name,args in {'NET_DVR_SetDVRConfig':[sd.I32,sd.U32,sd.I32,C.c_void_p,sd.U32],'NET_DVR_GetDeviceAbility':[sd.I32,sd.U32,C.c_char_p,sd.U32,C.c_void_p,sd.U32]}.items():
        fn=getattr(lib,name);fn.argtypes=args;fn.restype=sd.I32

def read_blob(lib,uid,group,channel):
    if getattr(lib,"native_protocol",False):return lib.read_blob(group,channel)
    command,_,size,_=GROUPS[group];buf=C.create_string_buffer(size);C.cast(buf,C.POINTER(sd.U32))[0]=size;returned=sd.U32()
    if not lib.NET_DVR_GetDVRConfig(uid,command,channel,buf,size,C.byref(returned)):
        if lib.NET_DVR_GetLastError() in (23,17):return None
        raise sd.sdk_error(lib,'Lettura impostazioni non riuscita: riprovare.')
    if returned.value!=size:raise sd.RecordingError('Versione dei parametri non compatibile: nessuna modifica eseguita.')
    return buf.raw

def ability(lib,uid,code,root,channel):
    if getattr(lib,"native_protocol",False):return lib.ability(code,root,channel)
    if root=='AudioVideoCompressInfo':content=f'<AudioChannelNumber>{channel}</AudioChannelNumber><VoiceTalkChannelNumber>{channel}</VoiceTalkChannelNumber><VideoChannelNumber>{channel}</VideoChannelNumber>'
    else:content=f'<{"ChannelNumber" if root=="CAMERAPARA" else "channelNO"}>{channel}</{"ChannelNumber" if root=="CAMERAPARA" else "channelNO"}>'
    request=f'<{root} version="2.0">{content}</{root}>'.encode();buf=C.create_string_buffer(1024*1024)
    if not lib.NET_DVR_GetDeviceAbility(uid,code,request,len(request),buf,len(buf)):
        if lib.NET_DVR_GetLastError() in (17,23,1000):return ET.Element('unavailable')
        raise sd.sdk_error(lib,'Lettura capacità temporaneamente non disponibile: riprovare.')
    try:
        data=buf.value
        if b'<!' in data:raise ValueError()
        return ET.fromstring(data)
    except (ET.ParseError,ValueError):return ET.Element('unavailable')

def decode(raw,field):
    offset=field['_offset'];fmt=field['_format']
    if fmt=='text':
        value=raw[offset:offset+32].split(b'\0',1)[0]
        try:return value.decode('utf-8')
        except UnicodeError:return value.decode('gb18030',errors='replace')
    if fmt=='grid':return [[bool(raw[offset+y*96+x]) for x in range(field['columns'])] for y in range(field['rows'])]
    if fmt=='schedule':
        stride=field.get('_stride',4)
        return [[f'{raw[offset+(day*8+part)*stride]:02}:{raw[offset+(day*8+part)*stride+1]:02}-{raw[offset+(day*8+part)*stride+2]:02}:{raw[offset+(day*8+part)*stride+3]:02}'+(f'/{raw[offset+(day*8+part)*stride+4]}' if stride==8 else '') for part in range(8)] for day in range(7)]
    value=struct.unpack_from('<'+('I' if fmt=='bitrate' else fmt),raw,offset)[0]
    if fmt=='bitrate':return value&0x7fffffff if value&0x80000000 else BITRATES[value] if value<len(BITRATES) else value
    if '_mask' in field:value=(value&field['_mask'])
    return value

def schema(group,raw,caps):
    fields=[]
    def add(key,label,offset,fmt='B',low=0,high=100,options=None,node=None,kind=None,**extra):
        if node and caps.find('.//'+node) is None:return
        field={'key':key,'label':label,'_offset':offset,'_format':fmt,'type':kind or ('select' if options is not None else 'number'),'min':low,'max':high,**extra}
        if node:
            n=caps.find('.//'+node);r=n.findtext('Range')
            try:
                if r:options={int(v):options.get(int(v),str(v)) if options else str(v) for v in r.split(',')}
                else:field['min']=int(n.findtext('Min') or n.get('min',low));field['max']=int(n.findtext('Max') or n.get('max',high))
            except ValueError:return
        if options is not None:field['options']=[{'value':v,'label':s} for v,s in options.items()];field['type']='select'
        field['value']=decode(raw,field);fields.append(field)
    yes={0:'Disattivato',1:'Attivato'}
    if group=='image':
        for key,label,offset,node in [('brightness','Luminosità',4,'BrightnessLevel'),('contrast','Contrasto',5,'ContrastLevel'),('sharpness','Nitidezza',6,'SharpnessLevel'),('saturation','Saturazione',7,'SaturationLevel'),('gain','Guadagno',12,'GainLevel'),('wdr_level','Intensità WDR',53,'WDRLevel1'),('noise_level','Riduzione rumore',109,'DigitalNoiseReductionLevel'),('noise_space','Riduzione rumore spaziale',110,'DigitalNoiseSpectralLevel'),('noise_time','Riduzione rumore temporale',111,'DigitalNoiseTemporalLevel')]:add(key,label,offset,node=node)
        for key,label,offset,node,opts in [('frequency','Frequenza rete elettrica',116,'PowerLineFrequencyMode',{0:'50 Hz',1:'60 Hz'}),('white_balance','Bilanciamento del bianco',20,'WhiteBalanceMode',{0:'Manuale',1:'Automatico',2:'Automatico 2',3:'Bloccato',4:'Esterno',5:'Interno',13:'Automatico'}),('exposure','Esposizione',28,'ExposureMode',{0:'Manuale',1:'Automatica'}),('wdr','Compensazione WDR',52,'WDREnabled',{0:'Spenta',1:'Accesa',2:'Automatica'}),('daynight','Visione giorno/notte',72,'DayNightFilterType',{0:'Giorno · colori',1:'Notte · bianco e nero',2:'Automatica',3:'A orario'}),('mirror','Orientamento immagine',118,'Mirror',{0:'Normale',1:'Specchio orizzontale',2:'Capovolta verticale',3:'Ruotata di 180°'}),('backlight','Compensazione controluce',84,'BacklightMode',{0:'Spenta',1:'Alto',2:'Basso',3:'Sinistra',4:'Destra',5:'Centro'}),('noise','Modalità riduzione rumore',108,'DigitalNoiseReductionEnable',{0:'Spenta',1:'Normale',2:'Esperta'})]:add(key,label,offset,node=node,options=opts)
        if caps.find('.//TimeSchedule') is not None:
            for key,label,offset,high in [('night_start_hour','Inizio notte · ora',74,23),('night_start_minute','Inizio notte · minuti',79,59),('night_end_hour','Fine notte · ora',75,23),('night_end_minute','Fine notte · minuti',81,59)]:add(key,label,offset,high=high)
        add('night_threshold','Soglia passaggio notte/giorno',77,node='NightToDayFilterLevel')
        add('night_delay','Ritardo cambio giorno/notte (s)',78,node='DayNightFilterTime')
        add('night_schedule','Abilita orario giorno/notte',73,node='SwitchScheduleEnabled',options=yes)
        # I valori di esposizione nuovi sono microsecondi, non gli indici della vecchia ability.
        if caps.find('.//Exposure') is not None:add('exposure_us','Tempo massimo esposizione (µs)',32,'I',20,1000000)
    elif group=='osd' and caps.find('.//OSD') is not None:
        add('name','Nome visualizzato nel video',4,'text',kind='text')
        for key,label,offset in [('show_name','Mostra nome',104),('show_date','Mostra data e ora',7676)]:add(key,label,offset,'I',options=yes)
        for key,label,offset,high in [('name_x','Posizione nome · X',108,704),('name_y','Posizione nome · Y',110,576),('date_x','Posizione data · X',7680,704),('date_y','Posizione data · Y',7682,576)]:add(key,label,offset,'H',high=high)
        add('week','Mostra giorno della settimana',7685,options=yes)
        add('date_format','Formato data',7684,options={0:'AAAA-MM-GG',1:'MM-GG-AAAA',4:'GG-MM-AAAA',6:'MM/GG/AAAA',7:'AAAA/MM/GG',8:'GG/MM/AAAA'})
        add('style','Aspetto delle scritte',7686,options={1:'Trasparenti e lampeggianti',2:'Trasparenti',3:'Lampeggianti',4:'Fisse e opache'})
    elif group=='motion' and caps.find('.//MotionDetection') is not None:
        add('enabled','Gestisci gli eventi di movimento',6913,options=yes)
        add('sensitivity','Sensibilità',6912,node='sensitivityLevel')
        add('show_motion','Evidenzia il movimento',6914,options=yes)
        rows=int(caps.findtext('.//Grid/VideoFormatP/rowGranularity') or '18');columns=int(caps.findtext('.//Grid/VideoFormatP/columnGranularity') or '22')
        if 1<=rows<=64 and 1<=columns<=96:add('area','Zone di rilevamento',768,'grid',kind='grid',rows=rows,columns=columns)
        add('schedule','Orari attivi · fino a 8 intervalli per giorno',7016,'schedule',kind='schedule')
    elif group=='encoding':
        constraints={}
        for prefix,title,offset,path,audio_node in [('main','Video principale',4,'.//MainChannel','MainAudioEncodeType'),('sub','Video secondario',88,'.//SubChannelEntry','SubAudioEncodeType')]:
            node=caps.find(path)
            if node is None:continue
            resolutions={};entries={}
            for e in node.findall('.//VideoResolutionEntry'):
                try:
                    index=int(e.findtext('Index'));resolutions[index]=(e.findtext('Resolution') or e.findtext('Name')).replace('*',' × ')
                    entries[str(index)]={'fps':[int(v) for v in e.findtext('VideoFrameRate','').split(',') if v.isdigit()],'min':int(e.findtext('VideoBitrate/Min','16')),'max':int(e.findtext('VideoBitrate/Max','16384'))}
                except (ValueError,AttributeError):continue
            if not entries:continue
            constraints[prefix]=entries
            add(prefix+'_resolution',title+' · risoluzione',offset+1,options=resolutions)
            codecs={int(v):{1:'H.264',10:'H.265'}.get(int(v),v) for v in node.findtext('VideoEncodeType/Range','').split(',') if v.isdigit()}
            if codecs:add(prefix+'_codec',title+' · codifica',offset+16,options=codecs)
            efficiency=node.findtext('VideoEncodeEfficiency/Range')
            if efficiency:add(prefix+'_efficiency',title+' · profilo codifica',offset+18,options={int(v):{0:'Base',1:'Principale',2:'Alto'}.get(int(v),v) for v in efficiency.split(',') if v.isdigit()})
            rates=sorted({v for e in entries.values() for v in e['fps']});add(prefix+'_fps',title+' · fotogrammi al secondo',offset+8,'I',options={v:FPS.get(v,str(v)) for v in rates})
            add(prefix+'_bitrate',title+' · bitrate (kbit/s)',offset+4,'bitrate',min(e['min'] for e in entries.values()),max(e['max'] for e in entries.values()))
            add(prefix+'_rate_mode',title+' · gestione bitrate',offset+2,options={0:'Variabile',1:'Costante'})
            add(prefix+'_quality',title+' · qualità',offset+3,options={0:'Massima',1:'Molto alta',2:'Alta',3:'Normale',4:'Bassa',5:'Minima'})
            add(prefix+'_audio',title+' · registra audio',offset,options={0:'Solo video',1:'Video e audio'},_mask=1)
            add(prefix+'_audio_codec',title+' · codifica audio',offset+17,node=audio_node,options={1:'G.711 µ-law',2:'G.711 A-law',7:'AAC'})
            interval=node.find('intervalIFrame')
            if interval is not None:add(prefix+'_keyframe',title+' · intervallo fotogrammi chiave',offset+12,'H',int(interval.get('min',1)),int(interval.get('max',100)))
        return fields,constraints
    elif group=='speaker':add('volume','Volume altoparlante',4)
    elif group=='recording':
        add('enabled','Registrazione sulla microSD',4,'I',options=yes)
        add('audio','Registra anche audio',497,options=yes)
        add('stream','Flusso da registrare',498,options={0:'Principale',1:'Secondario',2:'Entrambi',3:'Terzo'})
        add('post','Registrazione dopo evento',484,'I',options={0:'5 secondi',1:'10 secondi',2:'30 secondi',3:'1 minuto',4:'2 minuti',5:'5 minuti',6:'10 minuti'})
        add('pre','Registrazione prima evento',488,'I',options={0:'Spenta',1:'5 secondi',2:'10 secondi',3:'15 secondi',4:'20 secondi',5:'25 secondi',6:'30 secondi',7:'Massima'})
        for day,label in enumerate(['Lunedì','Martedì','Mercoledì','Giovedì','Venerdì','Sabato','Domenica']):
            add('all_day_'+str(day),label+' · tutto il giorno',8+day*4,'H',options=yes)
            add('type_'+str(day),label+' · tipo registrazione',10+day*4,options={0:'Continua',1:'Movimento',2:'Allarme',3:'Movimento o allarme',4:'Movimento e allarme',6:'Intelligente',13:'Tutti gli eventi'})
        add('schedule','Intervalli registrazione · tipo: 0 continua, 1 movimento, 2 allarme, 3 movimento o allarme, 6 intelligente',36,'schedule',kind='schedule',_stride=8)
    return fields,{}

def group_state(lib,uid,key,channel):
    raw=read_blob(lib,uid,key,channel)
    if raw is None:return None
    code,root=(9,'CAMERAPARA') if key=='image' else (8,'AudioVideoCompressInfo') if key=='encoding' else (14,'VideoPicAbility')
    caps=ability(lib,uid,code,root,channel) if key not in ('recording','speaker') else ET.Element('native')
    fields,constraints=schema(key,raw,caps)
    if not fields:return None
    return {'key':key,'title':GROUPS[key][3],'revision':lib.revision(key,channel) if getattr(lib,'native_protocol',False) else hashlib.sha256(raw).hexdigest(),'fields':fields,'constraints':constraints,'_raw':raw}

def public_group(group):return {k:[{a:b for a,b in f.items() if not a.startswith('_')} for f in v] if k=='fields' else v for k,v in group.items() if not k.startswith('_')}

def encode(raw,field,value):
    offset=field['_offset'];fmt=field['_format']
    if fmt=='text':
        if not isinstance(value,str) or any(ord(c)<32 for c in value) or len(value.encode('utf-8'))>31:raise ValueError('Nome troppo lungo: massimo 31 byte UTF-8.')
        data=value.encode('utf-8');raw[offset:offset+32]=data.ljust(32,b'\0');return
    if fmt=='grid':
        if not isinstance(value,list) or len(value)!=field['rows'] or any(not isinstance(r,list) or len(r)!=field['columns'] or any(type(v) is not bool for v in r) for r in value):raise ValueError('Zone non valide.')
        for y,row in enumerate(value):
            for x,enabled in enumerate(row):raw[offset+y*96+x]=int(enabled)
        return
    if fmt=='schedule':
        if not isinstance(value,list) or len(value)!=7 or any(not isinstance(day,list) or len(day)!=8 for day in value):raise ValueError('Orari non validi.')
        stride=field.get('_stride',4)
        for d,day in enumerate(value):
            ranges=[]
            for i,part in enumerate(day):
                import re
                match=re.fullmatch(r'(\d{2}):(\d{2})-(\d{2}):(\d{2})'+(r'/([0-9]{1,3})' if stride==8 else ''),str(part))
                if not match:raise ValueError('Usare HH:MM-HH:MM'+('/tipo' if stride==8 else '')+'.')
                pos=offset+(d*8+i)*stride
                # Only documented types can be chosen. A code outside that list (the
                # native wire alias 9 of type 6) is accepted only where the slot already
                # holds it, so it is preserved and never introduced.
                if stride==8 and int(match.group(5)) not in (0,1,2,3,4,6,13) and int(match.group(5))!=raw[pos+4]:raise ValueError('Usare HH:MM-HH:MM/tipo.')
                h,m,h2,m2=map(int,match.groups()[:4]);start=h*60+m;end=h2*60+m2
                if h>23 or m>59 or m2>59 or h2>24 or h2==24 and m2 or start>end or start==end and start!=0:raise ValueError('Intervallo orario non valido.')
                if end>start:
                    if any(start<b and end>a for a,b in ranges):raise ValueError('Gli intervalli dello stesso giorno si sovrappongono.')
                    ranges.append((start,end))
                raw[pos:pos+4]=bytes((h,m,h2,m2))
                if stride==8:raw[pos+4]=int(match.group(5))
        return
    if type(value) is not int:raise ValueError('Valore numerico non valido.')
    if 'options' in field:
        if value not in {v['value'] for v in field['options']}:raise ValueError('Opzione non supportata dal modello.')
    elif not field['min']<=value<=field['max']:raise ValueError('Valore fuori dai limiti della telecamera.')
    if fmt=='bitrate':value=BITRATES.index(value) if value in BITRATES else value|0x80000000;fmt='I'
    if '_mask' in field:value=(struct.unpack_from('<'+fmt,raw,offset)[0]&~field['_mask'])|value
    struct.pack_into('<'+fmt,raw,offset,value)

def field_bytes(field):
    """Posizioni della vista ABI che encode() puo' scrivere per un campo dello schema."""
    offset=field['_offset'];fmt=field['_format']
    if fmt=='text':return set(range(offset,offset+32))
    if fmt=='grid':return {offset+y*96+x for y in range(field['rows']) for x in range(field['columns'])}
    if fmt=='schedule':return set(range(offset,offset+7*8*field.get('_stride',4)))
    return set(range(offset,offset+struct.calcsize('<'+('I' if fmt=='bitrate' else fmt))))

def wire_bytes(field):
    """Posizioni del filo GET1002 di un campo osd/motion (la griglia e' una mappa di bit, 12 byte per riga)."""
    if field['_format']=='grid':return {608+y*12+x//8 for y in range(field['rows']) for x in range(field['columns'])}
    start,size=PICTURE_WIRE[field['key']];return set(range(start,start+size))

def relrec_flag(raw,wire):
    """Flag "registrazione collegata" del movimento sul canale 1 come letto ora dalla camera."""
    _,abi,byte,mask,_=KNOWN_OUTSIDE[0]
    return bool(wire[byte]&mask) if wire is not None else bool(raw[abi])

def changed_outside(before,after,excluded,wire):
    """Byte cambiati fuori dai campi modificati: (elenco pubblico, avvisi in italiano).

    Sull'SDK il confronto e' sulla vista ABI, sul nativo sul filo GET1002 (bit per bit nei byte
    noti). Solo lettura: nessun nuovo SET e nessun ripristino automatico.
    """
    view='wire' if wire else 'abi';found=[];warnings=[];unknown=[]
    for offset,(a,b) in enumerate(zip(before,after)):
        if a==b or offset in excluded:continue
        diff=a^b if wire else None
        for name,abi,byte,mask,message in KNOWN_OUTSIDE:
            if wire and offset==byte and diff&mask:
                diff&=~mask;was,now=bool(a&mask),bool(b&mask)
            elif not wire and offset==abi:
                diff=0;was,now=bool(a),bool(b)
            else:continue
            found.append({'view':view,'offset':offset,'name':name,'before':was,'after':now})
            warnings.append(message[0].upper()+message[1:]+' ('+name+').' if was and not now else
                            'La telecamera ha cambiato '+name+' fuori dai campi salvati: controllalo dall\'app EZVIZ.')
        if diff is None or diff:
            found.append({'view':view,'offset':offset,'name':None});unknown.append(offset)
    if len(before)!=len(after):unknown.append(min(len(before),len(after)))
    if unknown:
        where='filo GET1002, byte' if wire else 'vista SDK, offset'
        listed=', '.join(str(o) for o in unknown[:8])+(' e altri' if len(unknown)>8 else '')
        warnings.append(f'La telecamera ha cambiato anche {len(unknown)} byte fuori dai campi modificati ({where} {listed}): controlla le altre impostazioni, per esempio dall\'app EZVIZ.')
    return found,warnings

def save_group(lib,uid,channel,key,revision,changes,*,model='',confirm_relrec_loss=False):
    current=group_state(lib,uid,key,channel)
    if not current:raise sd.RecordingError('Impostazioni non esposte da questa telecamera.')
    if current['revision']!=revision:raise sd.RecordingError('Impostazioni cambiate da un altro accesso. Rileggere prima di salvare.')
    if not isinstance(changes,dict) or not 1<=len(changes)<=64:raise ValueError('Nessuna modifica valida.')
    fields={f['key']:f for f in current['fields']};raw=bytearray(current['_raw']);edited=[]
    for name,value in changes.items():
        if name not in fields:raise ValueError('Parametro non supportato.')
        if value!=fields[name]['value']:encode(raw,fields[name],value);edited.append(fields[name])
    picture=key in PICTURE_GROUPS;native=getattr(lib,'native_protocol',False)
    # Sul nativo la vista del pannello non contiene i byte fuori dai campi: si usa il filo letto ora.
    before_wire=lib.checked_original(key,channel,current) if picture and native else None
    if key=='encoding':
        for prefix,entries in current['constraints'].items():
            chosen={f['key']:decode(raw,f) for f in current['fields'] if f['key'].startswith(prefix+'_')}
            if chosen=={k:fields[k]['value'] for k in chosen}:continue
            limit=entries.get(str(chosen[prefix+'_resolution']))
            if not limit or chosen[prefix+'_fps'] not in limit['fps'] or not limit['min']<=chosen[prefix+'_bitrate']<=limit['max']:raise ValueError('Fotogrammi o bitrate non compatibili con la risoluzione scelta.')
    sent=raw!=current['_raw']
    # Conferma prima di inviare: solo per questa richiesta, mai ricordata; il campo non cambia via ne' permessi.
    if sent and picture and str(model or '').strip().upper() in RELREC_CLEARED_BY_SET1003 and confirm_relrec_loss is not True \
            and relrec_flag(current['_raw'],before_wire):
        return {'confirmation_required':True,'code':CONFIRM_RELREC_LOSS,'verified':False,'saved':False,
                'message':'Su questo modello di telecamera ogni salvataggio di "'+GROUPS[key][3]+'" disattiva la registrazione su movimento, '
                          'oggi attiva, e la telecamera non permette di riattivarla da qui: dopo il salvataggio andra\' riattivata '
                          'dall\'app EZVIZ. Nessuna modifica inviata. Usa "Salva comunque" per salvare lo stesso.'}
    if sent:
        if native:lib.write_blob(key,channel,current,bytes(raw))
        else:
            buf=C.create_string_buffer(bytes(raw),len(raw))
            if not lib.NET_DVR_SetDVRConfig(uid,GROUPS[key][1],channel,buf,len(raw)):raise sd.RecordingError('La telecamera ha rifiutato il salvataggio. Rileggere i valori prima di riprovare.')
    actual=group_state(lib,uid,key,channel)
    if not actual:raise sd.RecordingError('Salvataggio inviato; rilettura non riuscita. Aggiornare il pannello.')
    mismatch=[k for k in changes if next(f['value'] for f in actual['fields'] if f['key']==k)!=changes[k]]
    outside=[];warnings=[]
    if sent and picture:
        if native:
            excluded=set().union(*(wire_bytes(f) for f in edited))
            outside,warnings=changed_outside(before_wire,lib.checked_original(key,channel,actual),excluded,True)
        else:
            excluded=set().union(*(field_bytes(f) for f in edited))
            outside,warnings=changed_outside(current['_raw'],actual['_raw'],excluded,False)
    message=('Impostazioni salvate e verificate.' if not mismatch and not outside else
             'La telecamera ha normalizzato o ignorato alcuni valori: il pannello mostra i valori riletti.' if mismatch else
             'Valori salvati, ma la telecamera ha cambiato anche impostazioni non toccate dal pannello: salvataggio non verificato.')
    result={'group':public_group(actual),'verified':not mismatch and not outside,'message':' '.join([message,*warnings])}
    if outside:result.update(changed_outside=outside,warnings=warnings)
    return result

def settings_path(key,lens,native_settings=None):
    """Via di un gruppo, 'native' o 'sdk', decisa prima di aprire qualsiasi sessione.

    native_settings e' l'argomento Python privato di run: True forza tutto sul nativo e False
    tutto sull'SDK (strumenti di prova del proprietario); None, il default, applica
    NATIVE_DEFAULT_GROUPS. Lettura e salvataggio dello stesso gruppo passano dalla stessa via,
    quindi la revisione mostrata (filo nativo o ABI SDK) e' quella che il salvataggio verifica.
    """
    if native_settings is not None:return 'native' if native_settings else 'sdk'
    # Official SDK chosen by the administrator at server start (camera_backend), never by a request.
    if camera_backend.hikvision()=='sdk':return 'sdk'
    if key not in NATIVE_DEFAULT_GROUPS:return 'sdk'
    # image sugli obiettivi successivi: GET1067/SET1068 con il canale nella testata (byte 30:32),
    # come l'SDK (banco 2026-11-30); lettura fisica uguale all'SDK sulla C90, obiettivo 2.
    return 'native'

def _settings_session(path,row):
    # Nessun ripiego: se la sessione o un salvataggio della via scelta falliscono, l'errore
    # arriva all'interfaccia e l'altra via non viene aperta.
    return settings_session(row) if path=='native' else sd.session(row)

def run(row,request,*,_native_settings=None):
    operation=request.get('action');lens=request.get('lens',1)
    if type(lens) is not int or not 1<=lens<=4:raise ValueError('Obiettivo non valido.')
    if operation in ('ptz','stop','preset','ptz_info'):
        device=Onvif(row)
        device.restore(request['_onvif']) if request.get('_onvif') else device.discover()
        if operation=='ptz_info':
            cap=device.capabilities(lens)
            return {**cap,'_onvif':device.context(lens,cap)}
        if operation=='stop':device.stop(lens)
        elif operation=='preset':device.preset(lens,request['command'],request.get('id',''),request.get('name',''))
        else:
            speed=request.get('speed',.3);duration=request.get('duration',.25)
            if type(speed) not in (int,float) or not .1<=speed<=1 or type(duration) not in (int,float) or not .1<=duration<=.5:raise ValueError('Velocità o durata non valida.')
            device.move(lens,request.get('direction'),speed,duration)
        return {'message':'Comando completato.'}
    if _native_settings is not None and type(_native_settings) is not bool:raise ValueError('Selezione impostazioni non valida.')
    if operation=='save':
        key=request.get('group')
        if key not in GROUPS:raise ValueError('Gruppo non valido.')
        # Una sola via, quella della lettura: una scrittura incerta non si ripete mai, ne' qui ne' sull'altra.
        with _settings_session(settings_path(key,lens,_native_settings),row) as (lib,uid,first,count):
            signatures(lib)
            if lens>count:raise ValueError('Obiettivo non disponibile.')
            # confirm_relrec_loss vale solo per questa richiesta e solo per la conferma di save_group.
            return save_group(lib,uid,first+lens-1,key,request.get('revision'),request.get('changes'),
                              model=row.get('model',''),confirm_relrec_loss=request.get('confirm_relrec_loss') is True)
    if operation!='read':raise ValueError('Operazione non valida.')
    paths={key:settings_path(key,lens,_native_settings) for key in GROUPS};states={};lenses=[]
    for path in ('native','sdk'):
        keys=[key for key in GROUPS if paths[key]==path]
        if not keys:continue
        with _settings_session(path,row) as (lib,uid,first,count):
            signatures(lib)
            if lens>count:raise ValueError('Obiettivo non disponibile.')
            channel=first+lens-1;lenses.append(count)
            for key in keys:
                try:group=group_state(lib,uid,key,channel)
                except sd.RecordingError:
                    states[key]='error';continue
                states[key]=public_group(group) if group else None
    groups=[states[key] for key in GROUPS if isinstance(states[key],dict)]
    unavailable=[GROUPS[key][3] for key in GROUPS if states[key] is None]
    errors=[GROUPS[key][3] for key in GROUPS if states[key]=='error']
    if errors and not groups:raise sd.RetryableRecordingError('Telecamera occupata: rilettura delle impostazioni necessaria.')
    return {'groups':groups,'unavailable':unavailable,'errors':errors,'lenses':min(min(lenses),4),'model':row.get('model','')}
