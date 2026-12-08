# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Controllo ONVIF LAN: destinazioni fissate alla telecamera, impulsi PTZ con arresto."""
import base64
from datetime import datetime,timezone
import hashlib
import http.client
import secrets
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape,quoteattr
from localcamhub_app.cameras.sd_recordings import RecordingError,RetryableRecordingError

NS={'device':'http://www.onvif.org/ver10/device/wsdl','media':'http://www.onvif.org/ver10/media/wsdl','ptz':'http://www.onvif.org/ver20/ptz/wsdl'}
SCHEMA='http://www.onvif.org/ver10/schema'
class Onvif:
    def __init__(self,row):
        self.row=row;self.skew=0;self.paths={'device':'/onvif/device_service'};self.cached={}
        try:
            self.port=int(row.get('onvif_port') or (2020 if row.get('provider')=='tapo' else 80))
            if not 1<=self.port<=65535:raise ValueError()
        except (ValueError,TypeError):raise RecordingError('Porta ONVIF non valida.') from None
    def endpoint(self,path):return 'http://'+self.row['host']+(':'+str(self.port) if self.port!=80 else '')+path
    def restore(self,context):
        self.skew=context['skew'];self.profiles=context['profiles'];self.cached=context['capabilities']
        self.paths={k:self.path(self.endpoint(v)) for k,v in context['paths'].items()}
        return self
    def context(self,lens,cap):return {'skew':self.skew,'profiles':self.profiles,'paths':self.paths,'capabilities':{str(lens):cap}}
    def path(self,url):
        p=urlsplit(url)
        if p.scheme!='http' or p.hostname!=self.row['host'] or (p.port if p.port is not None else 80)!=self.port or p.username or p.password or p.fragment or not p.path.startswith('/onvif/') or p.query:
            raise RecordingError('Servizio ONVIF esterno alla telecamera: richiesta rifiutata.')
        return p.path
    def call(self,service,method,content='',auth=True):
        namespace=NS[service];header=''
        if auth:
            created=datetime.fromtimestamp(time.time()+self.skew,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ');nonce=secrets.token_bytes(20)
            digest=base64.b64encode(hashlib.sha1(nonce+created.encode()+self.row['password'].encode()).digest()).decode()
            wsse='http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd'
            token='http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest'
            header=f'<w:Security xmlns:w="{wsse}" xmlns:u="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"><w:UsernameToken><w:Username>{escape(self.row["username"])}</w:Username><w:Password Type="{token}">{digest}</w:Password><w:Nonce>{base64.b64encode(nonce).decode()}</w:Nonce><u:Created>{created}</u:Created></w:UsernameToken></w:Security>'
        envelope=f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:t="{namespace}" xmlns:tt="{SCHEMA}"><s:Header>{header}</s:Header><s:Body><t:{method}>{content}</t:{method}></s:Body></s:Envelope>'
        connection=http.client.HTTPConnection(self.row['host'],self.port,timeout=8)
        try:
            connection.request('POST',self.paths[service],envelope.encode(),{'Content-Type':f'application/soap+xml; charset=utf-8; action="{namespace}/{method}"','Connection':'close'})
            response=connection.getresponse();data=response.read(1024*1024+1)
            if len(data)>1024*1024 or b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():raise ValueError()
            tree=ET.fromstring(data)
            if response.status!=200 or tree.find('.//{*}Fault') is not None:raise RecordingError('Comando ONVIF rifiutato dalla telecamera.')
            return tree
        except (OSError,ValueError,ET.ParseError,http.client.HTTPException):raise RetryableRecordingError('La telecamera non risponde al controllo ONVIF: riprovare.') from None
        finally:connection.close()
    def discover(self):
        # Alcuni EZVIZ hanno un orologio UTC ONVIF errato: autentica sul loro orologio.
        try:
            clock=self.call('device','GetSystemDateAndTime',auth=False).find('.//{*}UTCDateTime')
            if clock is not None:
                parts=[int(clock.findtext('{*}Date/{*}'+k) or clock.findtext('{*}Time/{*}'+k)) for k in ('Year','Month','Day','Hour','Minute','Second')]
                self.skew=datetime(*parts,tzinfo=timezone.utc).timestamp()-time.time()
        except (RecordingError,TypeError,ValueError):pass
        tree=self.call('device','GetCapabilities','<t:Category>All</t:Category>')
        for kind,service in (('Media','media'),('PTZ','ptz')):
            url=tree.findtext('.//{*}'+kind+'/{*}XAddr')
            if url:self.paths[service]=self.path(url)
        if 'media' not in self.paths:raise RecordingError('Profili ONVIF non disponibili.')
        tree=self.call('media','GetProfiles');self.profiles=[];sources=[]
        for profile in tree.findall('.//{*}Profiles'):
            token=profile.get('token');config=profile.find('{*}PTZConfiguration');source=profile.findtext('{*}VideoSourceConfiguration/{*}SourceToken')
            if not token or config is None or not config.get('token'):continue
            if source not in sources:sources.append(source)
            if any(p['lens']==sources.index(source)+1 for p in self.profiles):continue
            self.profiles.append({'token':token,'configuration':config.get('token'),'lens':sources.index(source)+1})
        return self
    def profile(self,lens):
        profile=next((p for p in self.profiles if p['lens']==lens),None)
        if not profile or 'ptz' not in self.paths:raise RecordingError('Movimento non esposto per questo obiettivo.')
        return profile
    @staticmethod
    def token(profile):return '<t:ProfileToken>'+escape(profile['token'])+'</t:ProfileToken>'
    def capabilities(self,lens,full=True):
        if str(lens) in self.cached:return self.cached[str(lens)]
        profile=self.profile(lens);token=self.token(profile)
        tree=self.call('ptz','GetConfigurationOptions','<t:ConfigurationToken>'+escape(profile['configuration'])+'</t:ConfigurationToken>')
        result={'pan_tilt':tree.find('.//{*}ContinuousPanTiltVelocitySpace') is not None,'zoom':tree.find('.//{*}ContinuousZoomVelocitySpace') is not None,'presets':[],'home':False,'preset_supported':False,'max_presets':0}
        for name,tag in (('pan_space','ContinuousPanTiltVelocitySpace'),('zoom_space','ContinuousZoomVelocitySpace')):
            result[name]=tree.findtext('.//{*}'+tag+'/{*}URI') or ''
        if not full:return result
        # Non mostrare funzioni soltanto dichiarate in un elenco generico dell'SDK.
        try:
            nodes=self.call('ptz','GetNodes')
            result['home']=any(n.get('HomeSupported','false').lower()=='true' for n in nodes.findall('.//{*}PTZNode'))
            limits=[int(n.text or '0') for n in nodes.findall('.//{*}MaximumNumberOfPresets')]
            result['max_presets']=max(limits,default=0);result['preset_supported']=result['max_presets']>0
        except (RecordingError,ValueError):pass
        try:
            presets=self.call('ptz','GetPresets',token)
            result['presets']=[{'id':p.get('token'),'label':p.findtext('{*}Name') or 'Posizione '+str(i+1)} for i,p in enumerate(presets.findall('.//{*}Preset')) if p.get('token')][:64]
            result['preset_supported']=True
        except RecordingError:pass
        return result
    def stop(self,lens):
        for attempt in range(2):
            try:return self.call('ptz','Stop',self.token(self.profile(lens))+'<t:PanTilt>true</t:PanTilt><t:Zoom>true</t:Zoom>')
            except RetryableRecordingError:
                if attempt:raise
    def move(self,lens,direction,speed,duration):
        cap=self.capabilities(lens,full=False);profile=self.profile(lens)
        vectors={'up':(0,1),'down':(0,-1),'left':(-1,0),'right':(1,0),'up_left':(-1,1),'up_right':(1,1),'down_left':(-1,-1),'down_right':(1,-1)}
        if direction in vectors and cap['pan_tilt']:
            x,y=vectors[direction];velocity=f'<tt:PanTilt x="{x*speed}" y="{y*speed}" space={quoteattr(cap["pan_space"])}/>'
        elif direction in ('zoom_in','zoom_out') and cap['zoom']:
            velocity=f'<tt:Zoom x="{speed if direction=="zoom_in" else -speed}" space={quoteattr(cap["zoom_space"])}/>'
        else:raise RecordingError('Movimento non supportato da questo obiettivo.')
        try:
            self.call('ptz','ContinuousMove',self.token(profile)+'<t:Velocity>'+velocity+'</t:Velocity><t:Timeout>PT1S</t:Timeout>')
            time.sleep(duration)
        finally:
            # Il timeout della telecamera arresta entro 1s anche se il processo o la rete cade.
            self.stop(lens)
    def preset(self,lens,action,ident='',name=''):
        cap=self.capabilities(lens);content=self.token(self.profile(lens))
        if action=='home':
            if not cap['home']:raise RecordingError('Posizione iniziale non supportata.')
            self.call('ptz','GotoHomePosition',content);return
        if not cap['preset_supported']:raise RecordingError('Posizioni memorizzate non supportate.')
        if action in ('goto','remove'):
            if ident not in {p['id'] for p in cap['presets']}:raise RecordingError('Posizione non disponibile: aggiornare il pannello.')
            self.call('ptz','GotoPreset' if action=='goto' else 'RemovePreset',content+'<t:PresetToken>'+escape(ident)+'</t:PresetToken>')
        elif action=='set':
            # Tapo C200 answers SetPreset with success and saves nothing when its list is full.
            if cap.get('max_presets') and len(cap['presets'])>=cap['max_presets']:
                raise RecordingError('Elenco posizioni pieno: eliminare una posizione prima di salvarne un’altra.')
            self.call('ptz','SetPreset',content+'<t:PresetName>'+escape(name)+'</t:PresetName>')
        else:raise RecordingError('Comando posizione non valido.')
        if action in ('set','remove'):self.cached.pop(str(lens),None)
