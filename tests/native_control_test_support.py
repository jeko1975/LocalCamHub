# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Telecamera finta su TCP loopback e SDK finto in memoria; mai una telecamera reale.

La telecamera finta ascolta solo su 127.0.0.1. Le connessioni di camera_native
verso l'indirizzo di documentazione TEST_HOST vengono deviate verso di essa;
qualsiasi altra destinazione fa fallire il test. L'SDK finto e' un insieme di
funzioni Python: HCNetSDK.dll non viene mai caricata. Tutti i dati sono sintetici.
"""
from contextlib import contextmanager
import ctypes as C
import hashlib
import hmac
import json
from pathlib import Path
import random
import socket
import socketserver
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_settings as settings
from localcamhub_app.cameras.hikvision.camera_native_auth import auth_word,word_elapsed

TEST_HOST='192.0.2.55'
ROW={'provider':'hikvision','host':TEST_HOST,'username':'synthetic','password':'synthetic-only','model':'synthetic'}
_CONNECT=socket.create_connection
CHALLENGE=b'0123456789abcdef'
SALT=b'synthetic-salt'.ljust(64,b'\0')

def frame(family,status,body=b'',command=0):return struct.pack('!4I',16+len(body),family,status,command)+body

# Tolleranza della parola temporizzata (secondi dal login, come una telecamera reale che la
# confronta con il proprio orologio): fuori finestra la telecamera finta risponde 151.
TOLERANCE_SECONDS=5
def auth_valid(ident,seed,command,auth,elapsed=0,tolerance=TOLERANCE_SECONDS):
    """Parola valida per la sessione se codifica secondi entro la tolleranza da ``elapsed``."""
    if seed is None:return False
    return abs(word_elapsed(auth,ident,seed,command,CHALLENGE)-elapsed)<=tolerance

def _caps(root,inner):return f'<?xml version="1.0" encoding="UTF-8"?><{root} version="2.0">{inner}</{root}>'.encode()
def _level(name,low=0,high=100,attributes=False):
    return f'<{name} min="{low}" max="{high}"/>' if attributes else f'<{name}><Min>{low}</Min><Max>{high}</Max></{name}>'
def _range(name,values):return f'<{name}><Range>{values}</Range></{name}>'
def _stream(tag,entries,codecs,efficiency,audio,keyframe):
    rows=''.join(f'<VideoResolutionEntry><Index>{i}</Index><Name>{name}</Name><Resolution>{res}</Resolution><VideoFrameRate>{fps}</VideoFrameRate>'
                 f'<VideoBitrate><Min>{low}</Min><Max>{high}</Max></VideoBitrate></VideoResolutionEntry>' for i,name,res,fps,low,high in entries)
    return (f'<{tag}><VideoResolutionList>{rows}</VideoResolutionList>{_range("VideoEncodeType",codecs)}'
            +(_range('VideoEncodeEfficiency',efficiency) if efficiency else '')+f'<intervalIFrame min="{keyframe[0]}" max="{keyframe[1]}"/>'
            +f'<AudioEncodeList>{audio}</AudioEncodeList></{tag}>')

def model_capabilities():
    """XML sintetiche plausibili per C6N, H8c e C90: solo i nodi letti da schema()."""
    full_rates='1,2,3,4,5,6,7,8,9,10,11,12,13,14,17,18'
    c6n={
        9:_caps('CAMERAPARA',''.join(_level(n) for n in ('BrightnessLevel','ContrastLevel','SharpnessLevel','SaturationLevel'))
             +_range('PowerLineFrequencyMode','0,1')+_range('WhiteBalanceMode','1,13')+_range('ExposureMode','0,1')
             +_range('WDREnabled','0,1')+_level('WDRLevel1')+_range('DayNightFilterType','0,1,2')+_range('Mirror','0,1,2,3')
             +_range('BacklightMode','0,1')+_range('DigitalNoiseReductionEnable','0,1,2')+_level('DigitalNoiseReductionLevel')
             +_level('NightToDayFilterLevel',0,7)+_level('DayNightFilterTime',5,120)+'<Exposure><ExposureTime/></Exposure>'),
        14:_caps('VideoPicAbility','<channelNO>1</channelNO><OSD><ChannelName/><DateTime/></OSD><MotionDetection>'
             +_level('sensitivityLevel',0,100,True)+'<Grid><VideoFormatP><rowGranularity>18</rowGranularity><columnGranularity>22</columnGranularity></VideoFormatP></Grid></MotionDetection>'),
        8:_caps('AudioVideoCompressInfo','<VideoCompressInfo><ChannelList><ChannelEntry>'
             +_stream('MainChannel',[(1,'1080P','1920*1080',full_rates,32,8192),(2,'720P','1280*720',full_rates,32,4096)],'1,10','0,1,2',_range('MainAudioEncodeType','1,2,7'),(1,400))
             +_stream('SubChannelEntry',[(3,'VGA','640*360','1,2,3,4,5,6,7,8,9,10,11,12,13,14,17',16,1024)],'1','',_range('SubAudioEncodeType','1,2'),(1,200))
             +'</ChannelEntry></ChannelList></VideoCompressInfo>'),
    }
    h8c={
        9:_caps('CAMERAPARA',''.join(_level(n,attributes=True) for n in ('BrightnessLevel','ContrastLevel','SharpnessLevel','SaturationLevel','GainLevel'))
             +_range('PowerLineFrequencyMode','0,1')+_range('WhiteBalanceMode','0,1,2,3,13')+_range('ExposureMode','0,1')
             +_range('WDREnabled','0,1,2')+_level('WDRLevel1',0,100,True)+_range('DayNightFilterType','0,1,2,3')+_range('Mirror','0,3')
             +_range('BacklightMode','0,1,2,3,4,5')+_range('DigitalNoiseReductionEnable','0,1,2')+_level('DigitalNoiseReductionLevel')
             +_level('DigitalNoiseSpectralLevel')+_level('DigitalNoiseTemporalLevel')+'<TimeSchedule/>'+_range('SwitchScheduleEnabled','0,1')
             +_level('NightToDayFilterLevel',0,7)+_level('DayNightFilterTime',5,120)+'<Exposure/>'),
        14:_caps('VideoPicAbility','<channelNO>1</channelNO><OSD/><MotionDetection>'+_level('sensitivityLevel',0,5,True)
             +'<Grid><VideoFormatP><rowGranularity>18</rowGranularity><columnGranularity>22</columnGranularity></VideoFormatP></Grid></MotionDetection>'),
        8:_caps('AudioVideoCompressInfo','<VideoCompressInfo><ChannelList><ChannelEntry>'
             +_stream('MainChannel',[(1,'4MP','2560*1440','1,5,10,12,13,14,17,18',64,8192),(2,'1080P','1920*1080',full_rates,32,8192)],'1,10','1,2',_range('MainAudioEncodeType','7'),(1,400))
             +_stream('SubChannelEntry',[(3,'VGA','640*360','5,10,14,17',16,2048),(4,'QVGA','320*180','5,10',16,512)],'1,10','',_range('SubAudioEncodeType','7'),(1,200))
             +'</ChannelEntry></ChannelList></VideoCompressInfo>'),
    }
    c90={
        9:_caps('CAMERAPARA',''.join(_level(n) for n in ('BrightnessLevel','ContrastLevel','SaturationLevel'))
             +_range('PowerLineFrequencyMode','0,1')+_range('DayNightFilterType','0,1,2')+_range('Mirror','0,1,2,3')
             +_range('DigitalNoiseReductionEnable','0,1')+_level('DigitalNoiseReductionLevel')+_level('DayNightFilterTime',3,30)),
        14:_caps('VideoPicAbility','<channelNO>1</channelNO><OSD/><MotionDetection>'+_level('sensitivityLevel',0,100,True)
             +'<Grid><VideoFormatP><rowGranularity>15</rowGranularity><columnGranularity>20</columnGranularity></VideoFormatP></Grid></MotionDetection>'),
        8:_caps('AudioVideoCompressInfo','<VideoCompressInfo><ChannelList><ChannelEntry>'
             +_stream('MainChannel',[(1,'2K','2304*1296','5,10,12,13,14,17',64,4096)],'10','1',_range('MainAudioEncodeType','1,7'),(1,100))
             +_stream('SubChannelEntry',[(3,'VGA','640*360','5,10,14',16,768)],'10','',_range('SubAudioEncodeType','1'),(1,100))
             +'</ChannelEntry></ChannelList></VideoCompressInfo>'),
    }
    return {'C6N':c6n,'H8c':h8c,'C90':c90}

def _image_wire():
    from localcamhub_app.cameras.hikvision import camera_native_ccdparamcfg_set as ccd
    cases=json.loads((Path(__file__).resolve().parent / 'fixtures' / 'test_ccdparamcfg_sdk_contract_fixtures.json').read_bytes())['cases']
    sdk=bytearray.fromhex(next(c for c in cases if c['name']=='same_input_channel1')['input_hex'])
    # Valori a meta' scala per luminosita'/contrasto/nitidezza/saturazione ed esposizione 1000 us.
    sdk[4:8]=bytes((50,50,50,50));struct.pack_into('<I',sdk,32,1000)
    return ccd.encode_payload(bytes(sdk))

def _picture_wire(seed):
    from localcamhub_app.cameras.hikvision import camera_native_piccfg_set as picture
    rng=random.Random(seed);w=bytearray(rng.randbytes(picture.WIRE_SIZE))
    struct.pack_into('!I',w,0,picture.WIRE_SIZE);w[4:36]=b'SYNTHETIC-CAM'.ljust(32,b'\0');w[112:116]=b'\0\0\0\1';w[360:608]=bytes(248)
    for start,end in picture.ZERO_WIRE_RANGES:w[start:end]=bytes(end-start)
    struct.pack_into('!IHH',w,104,1,rng.randint(0,704),rng.randint(0,576));struct.pack_into('!IHH',w,1932,1,rng.randint(0,704),rng.randint(0,576))
    w[1940:1944]=bytes((0,1,2,0));w[1376:1379]=bytes((3,1,0))
    day=bytes((0,0,24,0))+bytes(28);w[1400:1624]=day*7;w[136:360]=day*7;w[1672:1896]=bytes(224)
    return bytes(w)

def _encoding_record(stream,resolution,bitrate,fps,keyframe,codec,audio):
    out=bytearray(28);out[0]=stream;out[1]=resolution;out[3]=2
    struct.pack_into('!IIH',out,4,bitrate,fps,keyframe);out[16]=codec;out[17]=audio;out[18]=1
    out[20]=3;out[21]=4;out[22]=50;out[23]=1;struct.pack_into('!H',out,26,0x8040);return bytes(out)

def _encoding_wire():
    data=struct.pack('!I',116)+_encoding_record(3,1,22,17,50,1,7)+b'\x03'+b'\xff'*27
    return data+_encoding_record(0x81,1,22,17,50,1,7)+_encoding_record(3,3,15,14,25,1,7)

def _recording_wire(seed):
    rng=random.Random(seed);raw=bytearray(508)
    struct.pack_into('!II',raw,0,508,1)
    for day in range(7):
        struct.pack_into('!H',raw,8+day*4,rng.choice((0,1)));raw[10+day*4]=rng.choice((0,1,3,6))
        for slot in range(8):
            pos=36+(day*8+slot)*8;raw[pos:pos+5]=bytes((slot*3,0,slot*3+2,30,rng.choice((0,1,2,3,6))))
    struct.pack_into('!III',raw,484,rng.randrange(7),rng.randrange(8),0);raw[496:500]=bytes((0,1,0,0))
    return bytes(raw)

def wire_blobs(seed=0):
    """Risposte GET sintetiche con la forma misurata sulle telecamere reali (non dati reali).

    Parole di dimensione in testa (152/1968/116/WORD68/508) e byte riservati a zero,
    come nelle GET confrontate con l'SDK su C6N/H8c/C90: le scritture protette
    rifiutano prima dell'invio un profilo diverso, quindi una fixture con byte
    casuali non rappresenterebbe una telecamera.
    """
    speaker=bytearray(68);struct.pack_into('!H',speaker,0,68);speaker[4]=50
    return {0x111096:_image_wire(),0x110010:_picture_wire(seed+7),0x110040:_encoding_wire(),0x113026:bytes(speaker),0x110020:_recording_wire(seed+1)}

def sdk_view(group,wire):
    """Vista che l'SDK restituisce per una GET (encoding: normalizzazione verificata sulle camere)."""
    if group=='encoding':
        from localcamhub_app.cameras.hikvision import camera_native_compresscfg_v30 as compresscfg_v30
        return compresscfg_v30.sdk_view(wire)
    return settings.view(group,wire)

# Prima prova fisica nativa (ottobre 2026, volume su C6N/H8c/C90): conferma con seconda parola e
# stato a 1, senza dati. Letta da Wire.frame come (16, 1, 1, 0); dimensione e quarta parola non
# erano controllate dalla build di prova. Vedi docs/integration/speaker.md.
PHYSICAL_ACK=struct.pack('!4I',16,1,1,0)
SET_TO_GET={values[1]:(values[0],values[3]) for values in settings.GROUPS.values()}

MODELS={'C6N':{'first':1,'count':1},'H8c':{'first':1,'count':1},'C90':{'first':1,'count':2,'unsupported':{0x110020}}}

class FakeCamera:
    """Telecamera finta: login RSA/HMAC verificato, comandi con parola di autenticazione verificata."""
    def __init__(self,*,model='C6N',password='synthetic-only',login='ok',first=None,count=None,unsupported=(),abilities=None,
                 stall=(),close=(),status=None,ability_prefix=b'',set_script=(),blobs=None,serial=b''):
        spec=MODELS.get(model,{});self.model=model;self.password=password.encode();self.login_mode=login;self.serial=serial
        # SET: ogni voce {'ack': bytes|'close'|'stall', 'store': True|False}; di default la conferma
        # della prova fisica e i byte ricevuti diventano la nuova GET. self.sets: pacchetti SET ricevuti.
        self.set_script=list(set_script);self.sets=[]
        self.first=spec.get('first',1) if first is None else first;self.count=spec.get('count',1) if count is None else count
        self.unsupported=set(spec.get('unsupported',()))|set(unsupported);self.blobs=dict(wire_blobs() if blobs is None else blobs)
        self.abilities=model_capabilities().get(model,{}) if abilities is None else abilities;self.ability_prefix=ability_prefix
        self.stall=set(stall);self.close=set(close);self.status=dict(status or {})
        self.lock=threading.Lock();self.log=[];self.logins=0;self.logouts=0;self.connections=0;self.bad_auth=0
        self.sessions={};self.released=threading.Event();self._next=1
        # Orologio della telecamera finta (sostituibile nei test) e istante di login per sessione.
        self.clock=time.monotonic;self.login_times={};self.late_auth=0
        camera=self
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):camera._serve(self.request)
        class Server(socketserver.ThreadingTCPServer):
            daemon_threads=True;allow_reuse_address=False
        self.server=Server(('127.0.0.1',0),Handler);self.port=self.server.server_address[1]
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
    def __enter__(self):
        self.thread.start()
        self._patch=patch.object(native.socket,'create_connection',self.connect);self._patch.start();return self
    def __exit__(self,*args):
        self._patch.stop();self.released.set();self.server.shutdown();self.server.server_close();self.thread.join(5)
    def connect(self,address,timeout=None,*args,**kwargs):
        if tuple(address)!=(TEST_HOST,8000):raise AssertionError('Destinazione non sintetica bloccata.')
        with self.lock:self.connections+=1
        return _CONNECT(('127.0.0.1',self.port),timeout)
    @staticmethod
    def _exact(sock,count):
        data=bytearray()
        while len(data)<count:
            chunk=sock.recv(count-len(data))
            if not chunk:return None
            data.extend(chunk)
        return bytes(data)
    def _packet(self,sock):
        header=self._exact(sock,16)
        if header is None:return None
        size,family,auth,command=struct.unpack('!4I',header)
        body=self._exact(sock,size-16) if size>16 else b''
        return None if body is None else (family,auth,command,body)
    def _serve(self,sock):
        sock.settimeout(10)
        try:
            while True:
                packet=self._packet(sock)
                if packet is None:return
                family,auth,command,body=packet
                if command==0x10000:reply=self._login(body)
                else:reply=self._command(family,auth,command,body)
                if reply=='close':return
                if reply=='stall':self.released.wait(15);return
                sock.sendall(reply)
        except OSError:return
    def _login(self,body):
        username=body[20:68].rstrip(b'\0')
        if len(body)>68+32+16:  # primo passo: chiave pubblica effimera del client
            if self.login_mode=='close_before_challenge':return 'close'
            if self.login_mode=='stall_before_challenge':return 'stall'
            self._public=serialization.load_der_public_key(body[68:]);self._username=username
            encrypted=self._public.encrypt(CHALLENGE,padding.PKCS1v15())
            return frame(1,1,encrypted+SALT)
        primary=body[20:52];secondary=body[52:68]
        if self.login_mode=='close_after_credentials':return 'close'
        if self.login_mode=='stall_after_credentials':return 'stall'
        digest=hashlib.sha256(self._username+SALT+self.password).hexdigest().encode()
        ok=hmac.compare_digest(secondary,hmac.new(CHALLENGE,digest,hashlib.md5).digest()) and primary==hmac.new(CHALLENGE,self._username,hashlib.md5).digest().ljust(32,b'\0')
        info=bytearray(80)
        if ok and self.login_mode=='ok':
            with self.lock:
                ident=struct.pack('!I',0x01020300+self._next);self._next+=1;seed=12345678+self._next
                self.sessions[ident]=seed;self.login_times[ident]=self.clock();self.logins+=1
            info[:4]=ident;info[4:4+len(self.serial)]=self.serial;info[53]=self.count;info[54]=self.first
            return frame(seed,1,bytes(info))
        return frame(1,1,bytes(info))  # password errata o utente bloccato: sessione nulla
    def check_auth(self,ident,seed,command,auth):
        """'ok', 'late' (parola corretta ma fuori tempo: stato 151) o 'bad'."""
        if seed is None:return 'bad'
        now=self.clock();elapsed=now-self.login_times.get(ident,now)
        encoded=word_elapsed(auth,ident,seed,command,CHALLENGE)
        if abs(encoded-elapsed)<=TOLERANCE_SECONDS:return 'ok'
        return 'late' if encoded<2**20 else 'bad'
    def auth_ok(self,ident,seed,command,auth):return self.check_auth(ident,seed,command,auth)=='ok'
    def _command(self,family,auth,command,body):
        ident=body[4:8];tail=body[16:]
        with self.lock:
            seed=self.sessions.get(ident)
            verdict=self.check_auth(ident,seed,command,auth);valid=verdict=='ok'
            self.log.append((command,tail,valid))
            if not valid:self.bad_auth+=1
            if verdict=='late':self.late_auth+=1
        if verdict=='late':return frame(1,151)
        if not valid:return frame(1,0)
        if command in self.close:return 'close'
        if command in self.stall:return 'stall'
        if command in self.status:return frame(1,self.status[command])
        if command==0x10100:
            with self.lock:self.sessions.pop(ident,None);self.logouts+=1
            return frame(1,1)
        if command in self.unsupported:return frame(1,13)
        if command in SET_TO_GET:
            get,channel_tail=SET_TO_GET[command]
            with self.lock:
                self.sets.append(struct.pack('!4I',16+len(body),family,auth,command)+body)
                action=self.set_script.pop(0) if self.set_script else {}
                if action.get('store',True):self.blobs[get]=tail[4:] if channel_tail else tail
            return action.get('ack',PHYSICAL_ACK)
        if command==0x11000:
            code=struct.unpack_from('!I',tail)[0];xml=self.abilities.get(code)
            if xml is None:return frame(1,13)
            return frame(0x4d2,1,self.ability_prefix+xml+b'\0'*7)
        if command in self.blobs:return frame(sum(self.blobs[command])+1,1,self.blobs[command])
        return frame(1,23)
    def commands(self):return [entry[0] for entry in self.log]

class FakeSDK:
    """Funzioni Python con la forma delle chiamate usate da camera_control; nessuna DLL."""
    def __init__(self,*,model='C6N',first=None,count=None,login_error=0,read_error=None,read_errors=None,ability_error=None,set_error=0,abilities=None):
        spec=MODELS.get(model,{})
        self.first=spec.get('first',1) if first is None else first;self.count=spec.get('count',1) if count is None else count
        self.abilities=model_capabilities().get(model,{}) if abilities is None else abilities
        self.views={}
        for group,(get,_,_,_) in settings.GROUPS.items():self.views[group]=sdk_view(group,wire_blobs()[get])
        self.unsupported_groups={'recording'} if 'unsupported' in spec else set()
        self.login_error=login_error;self.read_error=read_error;self.read_errors=dict(read_errors or {});self.ability_error=ability_error;self.set_error=set_error
        self.last=0;self.requests=[];self.logouts=0;self.saved=[];self.logins=0;self.reads=[];self.writes=[]
        from localcamhub_app.cameras import camera_control as control
        sdk_groups={values[0]:group for group,values in control.GROUPS.items()}
        def fail(code):self.last=code;return 0
        def login(login,info):
            if self.login_error:fail(self.login_error);return -1
            self.logins+=1;raw=bytearray(1024);raw[52]=self.count;raw[53]=self.first;C.memmove(info,bytes(raw),len(raw));return 7
        def logout(uid):self.logouts+=1;return 1
        def get_config(uid,command,channel,buffer,size,returned):
            group=sdk_groups[command];self.reads.append((command,channel))
            code=self.read_errors.get(group,self.read_error)
            if code:return fail(code)
            if group in self.unsupported_groups:return fail(23)
            data=self.views[group];C.memmove(buffer,data,len(data));returned._obj.value=len(data);return 1
        def ability(uid,code,request,length,buffer,size):
            self.requests.append((code,bytes(request[:length])))
            if self.ability_error:return fail(self.ability_error)
            xml=self.abilities.get(code)
            if xml is None:return fail(23)
            C.memmove(buffer,xml,len(xml));return 1
        def set_config(uid,command,channel,buffer,size):
            self.writes.append((command,channel))
            if self.set_error:return fail(self.set_error)
            data=C.string_at(buffer,size);self.saved.append(data)
            # Come una telecamera: la GET successiva rilegge cio' che la SET ha scritto (osd e motion condividono 1002/1003).
            for group,values in control.GROUPS.items():
                if values[1]==command and size==len(self.views[group]):self.views[group]=data
            return 1
        self.lib=SimpleNamespace(NET_DVR_Login_V40=login,NET_DVR_Logout=logout,NET_DVR_GetDVRConfig=get_config,NET_DVR_GetDeviceAbility=ability,
                                 NET_DVR_SetDVRConfig=set_config,NET_DVR_GetLastError=lambda:self.last)
    @contextmanager
    def installed(self):
        # The SDK adapter lives in sd_recordings_sdk; sd_recordings only re-exports it by name.
        from localcamhub_app.cameras import sd_recordings_sdk as sdk
        with patch.object(sdk,'library',return_value=self.lib):yield self.lib

@contextmanager
def no_vendor_sdk(message='SDK caricato'):
    """Fa fallire ogni caricamento della DLL e ogni sessione SDK, dove vivono davvero.

    sd_recordings riesporta library/session per nome: un patch su sd_recordings
    soltanto non raggiungerebbe le chiamate interne di sd_recordings_sdk.
    """
    from localcamhub_app.cameras import sd_recordings as sd
    from localcamhub_app.cameras import sd_recordings_sdk as sdk
    with patch.object(sdk,'library',side_effect=AssertionError(message)),patch.object(sd,'library',side_effect=AssertionError(message)),\
         patch.object(sdk,'session',side_effect=AssertionError(message)),patch.object(sd,'session',side_effect=AssertionError(message)):yield

def public(result):
    """Risultato di camera_control.run confrontabile: la revisione dipende dal formato."""
    groups=[{k:v for k,v in group.items() if k!='revision'} for group in result['groups']]
    return {**result,'groups':groups}
