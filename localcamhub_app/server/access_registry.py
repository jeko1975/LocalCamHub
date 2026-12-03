# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Identita' locali, registro PC e permessi. Token opachi, mai nomi/IP come prova d'identita'."""
from copy import deepcopy
from datetime import datetime,timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time

RIGHTS=('view','recordings','ptz','configure')
DEFAULT_ACL={'all':['view','recordings','ptz'],'cameras':{}}
RESOURCE=re.compile(r'^(?:ip:[a-z0-9_-]{1,48}|meet:cam-[a-z0-9_-]{1,80})$')
TOKEN=re.compile(r'^[A-Za-z0-9_-]{43}$')
PC_COOKIE='__Host-localcamhub_pc';SESSION_COOKIE='__Host-localcamhub_session';DESKTOP_COOKIE='__Host-localcamhub_desktop'

class AccessError(ValueError):pass

def stamp():return datetime.now(timezone.utc).isoformat(timespec='seconds')
def digest(value):return hashlib.sha256(value.encode()).hexdigest()
def text(value,maximum=100):
    if not isinstance(value,str) or not value.strip() or len(value)>maximum or any(ord(c)<32 for c in value):raise AccessError('Nome non valido.')
    return value.strip()
def acl(value,inherit=True):
    if value is None and inherit:return None
    if not isinstance(value,dict) or set(value)!={'all','cameras'} or not isinstance(value['cameras'],dict) or len(value['cameras'])>256:raise AccessError('Permessi non validi.')
    def rights(items):
        if not isinstance(items,list) or len(items)>4 or any(type(v) is not str or v not in RIGHTS for v in items) or len(set(items))!=len(items):raise AccessError('Permessi non validi.')
        result=[r for r in RIGHTS if r in items]
        if 'view' not in result and result:raise AccessError('Per abilitare altre funzioni serve anche la visualizzazione.')
        return result
    cameras={}
    for key,items in value['cameras'].items():
        if not isinstance(key,str) or not RESOURCE.fullmatch(key):raise AccessError('Telecamera non valida.')
        cameras[key]=rights(items)
    return {'all':rights(value['all']),'cameras':cameras}

def panel_view(value):
    if not isinstance(value,dict) or set(value)!={'groups','active'} or not isinstance(value['groups'],list) or len(value['groups'])>32:raise AccessError('Gruppi non validi.')
    groups=[];ids=set();total=0
    for group in value['groups']:
        if not isinstance(group,dict) or set(group)!={'id','name','cameras'} or not isinstance(group['id'],str) or not re.fullmatch(r'[a-z0-9_-]{1,40}',group['id']) or group['id'] in ids or not isinstance(group['cameras'],list):raise AccessError('Gruppo non valido.')
        ids.add(group['id']);names=set();cameras=[]
        for item in group['cameras']:
            if not isinstance(item,dict) or set(item)!={'name','size'} or not isinstance(item['name'],str) or not re.fullmatch(r'cam-[a-z0-9_-]{1,100}',item['name']) or item['name'] in names or type(item['size']) is not int or item['size'] not in (1,2,4):raise AccessError('Riquadro non valido.')
            names.add(item['name']);cameras.append(dict(item));total+=1
            if total>512:raise AccessError('Troppi riquadri.')
        groups.append({'id':group['id'],'name':text(group['name'],80),'cameras':cameras})
    if not isinstance(value['active'],str) or (value['active'] not in ids if ids else value['active']!=''):raise AccessError('Gruppo attivo non valido.')
    return {'groups':groups,'active':value['active']}

def filter_view(value,allowed):
    result=deepcopy(value)
    for key in ('selected','featured'):result[key]=[n for n in result[key] if allowed(n)]
    if 'panel' in result:
        for group in result['panel']['groups']:group['cameras']=[c for c in group['cameras'] if allowed(c['name'])]
    if 'tabs' in result:
        for key,frames in result['tabs'].items():result['tabs'][key]=[c for c in frames if allowed(c['name'])]
    return result

def view_profile(value):
    if not isinstance(value,dict) or not {'tab','selected','layout','featured'}<=set(value) or set(value)-{'tab','selected','layout','featured','panel','tabs'} or value['tab'] not in ('all','meet','ip','custom') or value['layout'] not in ('compact','large','focus'):raise AccessError('Vista non valida.')
    result={'tab':value['tab'],'layout':value['layout']}
    for key in ('selected','featured'):
        items=value[key]
        if not isinstance(items,list) or len(items)>512 or any(not isinstance(n,str) or not re.fullmatch(r'cam-[a-z0-9_-]{1,100}',n) for n in items) or len(set(items))!=len(items):raise AccessError('Telecamere della vista non valide.')
        result[key]=list(items)
    if 'panel' in value:result['panel']=panel_view(value['panel'])
    if 'tabs' in value:
        tabs=value['tabs']
        if not isinstance(tabs,dict) or set(tabs)-{'all','meet','ip'}:raise AccessError('Viste non valide.')
        result['tabs']={key:panel_view({'active':key,'groups':[{'id':key,'name':key,'cameras':frames}]})['groups'][0]['cameras'] for key,frames in tabs.items()}
    return result

def profile(value):
    if not isinstance(value,dict) or set(value)!={'id','name','kind','value'} or not isinstance(value['id'],str) or not re.fullmatch('[a-f0-9]{24}',value['id']) or value['kind'] not in ('view','permissions'):raise AccessError('Profilo non valido.')
    return {'id':value['id'],'name':text(value['name'],80),'kind':value['kind'],'value':view_profile(value['value']) if value['kind']=='view' else acl(value['value'],False)}

def password_hash(password):
    if not isinstance(password,str) or not 9<=len(password)<=256 or not any(c.islower() for c in password) or not any(c.isupper() for c in password) or not any(c.isdigit() for c in password) or not any(not c.isalnum() and not c.isspace() for c in password):raise AccessError('La password deve contenere da 9 a 256 caratteri, con minuscola, maiuscola, numero e simbolo.')
    salt=secrets.token_bytes(16)
    result=hashlib.scrypt(password.encode(),salt=salt,n=32768,r=8,p=3,maxmem=64*1024**2,dklen=32)
    return salt.hex()+':'+result.hex()

def password_matches(password,stored):
    try:
        if not isinstance(password,str) or len(password)>256:return False
        salt,expected=stored.split(':');candidate=hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=32768,r=8,p=3,maxmem=64*1024**2,dklen=32)
        return hmac.compare_digest(candidate,bytes.fromhex(expected))
    except (ValueError,TypeError,AttributeError):return False

class Registry:
    def __init__(self,path,protect=lambda p:None,clock=time.time):
        self.path=Path(path);self.protect=protect;self.clock=clock;self.lock=threading.RLock();self.sessions={};self.attempts={};self.persisted=0;self.fault=False
        self.data={'version':1,'revision':0,'mode':'automatic','require_login':False,'default_acl':deepcopy(DEFAULT_ACL),'devices':{},'users':{}}
        if self.path.exists():
            try:
                self.protect(self.path);data=json.loads(self.path.read_text('utf-8-sig'));self.validate(data);self.data=data
            except (OSError,ValueError,TypeError,KeyError):self.fault=True
        if not self.fault:
            try:self.recover_devices()
            except (OSError,ValueError,TypeError,KeyError):self.fault=True
    def recover_devices(self):
        """Applica soltanto un piano locale esplicito, prima di accettare connessioni."""
        pending=self.path.with_suffix('.recovery.json')
        if not pending.exists():return
        self.protect(pending)
        if pending.stat().st_size>16384:raise AccessError('Piano recupero PC troppo grande.')
        plan=json.loads(pending.read_text('utf-8-sig'))
        if not isinstance(plan,dict) or set(plan)!={'version','id','merges'} or plan['version']!=1 or not isinstance(plan['id'],str) or not re.fullmatch('[a-f0-9]{32}',plan['id']) or not isinstance(plan['merges'],list) or not 1<=len(plan['merges'])<=100:raise AccessError('Piano recupero PC non valido.')
        pairs=plan['merges'];sources=set();targets=set()
        for pair in pairs:
            if not isinstance(pair,dict) or set(pair)!={'keep','duplicate'} or any(not isinstance(pair[k],str) or not re.fullmatch('[a-f0-9]{24}',pair[k]) for k in pair) or pair['keep']==pair['duplicate'] or pair['duplicate'] in sources:raise AccessError('Identita recupero PC non valide.')
            sources.add(pair['duplicate']);targets.add(pair['keep'])
        if sources&targets:raise AccessError('Piano recupero PC incrociato.')
        if self.data.get('pc_recovery_id')!=plan['id']:
            data=deepcopy(self.data)
            for pair in pairs:
                keep=data['devices'].get(pair['keep']);duplicate=data['devices'].get(pair['duplicate'])
                if not keep or not duplicate:raise AccessError('Postazione recupero PC non trovata.')
                remaining=deepcopy(data);remaining['devices'].pop(pair['duplicate'])
                if duplicate['stream'] in json.dumps(remaining):raise AccessError('Il canale duplicato e usato da una configurazione: recupero rinviato.')
                keep['key_aliases']=keep.get('key_aliases',[])+[duplicate['key_hash']]+duplicate.get('key_aliases',[]);keep.setdefault('desktop_keys',{}).update(duplicate.get('desktop_keys',{}))
                if duplicate['last_seen']>keep['last_seen']:keep.update(last_seen=duplicate['last_seen'],last_ip=duplicate['last_ip'])
                del data['devices'][pair['duplicate']]
            data['pc_recovery_id']=plan['id'];self.validate(data)
            backup=self.path.with_name(self.path.stem+'.before-pc-recovery-'+plan['id']+'.json')
            if backup.exists():
                self.protect(backup)
                if json.loads(backup.read_text('utf-8-sig'))!=self.data:raise AccessError('Copia recupero PC gia presente e diversa.')
            else:
                backup.touch(exist_ok=False);self.protect(backup)
                with backup.open('w',encoding='utf-8') as out:json.dump(self.data,out,ensure_ascii=True);out.flush();os.fsync(out.fileno())
            self.save(data)
        pending.replace(self.path.with_name(self.path.stem+'.recovery.applied-'+plan['id']+'.json'))

    def validate(self,data):
        if data['version']!=1 or data['mode'] not in ('automatic','manual') or type(data['require_login']) is not bool or type(data['revision']) is not int:raise AccessError('Registro non valido.')
        acl(data['default_acl'],False)
        for key in ('web_require_login','server_require_login'):
            if type(data.get(key,key=='web_require_login')) is not bool:raise AccessError('Regola accesso non valida.')
        if data.get('server_require_login',False) and not any(u.get('enabled') and u.get('access_admin') and u.get('password_hash') for u in data['users'].values()):raise AccessError('Conservare un amministratore abilitato con password per proteggere il server.')
        if type(data.get('admin_setup_complete',False)) is not bool:raise AccessError('Registro non valido.')
        setup=data.get('admin_setup')
        if setup is not None and (not isinstance(setup,dict) or set(setup)!={'hash','expires'} or not isinstance(setup['hash'],str) or not re.fullmatch('[a-f0-9]{64}',setup['hash']) or type(setup['expires']) is not int or setup['expires']<=0):raise AccessError('Attivazione non valida.')
        if not isinstance(data['devices'],dict) or not isinstance(data['users'],dict) or len(data['devices'])>2000 or len(data['users'])>1000:raise AccessError('Registro non valido.')
        profiles=data.get('profiles',{})
        if not isinstance(profiles,dict) or len(profiles)>256:raise AccessError('Troppi profili.')
        for key,item in profiles.items():
            if profile(item)['id']!=key:raise AccessError('Profilo non valido.')
        recovery_id=data.get('pc_recovery_id','')
        if not isinstance(recovery_id,str) or recovery_id and not re.fullmatch('[a-f0-9]{32}',recovery_id):raise AccessError('Recupero PC non valido.')
        identity_hashes=[]
        for key,device in data['devices'].items():
            if device['id']!=key or not re.fullmatch('[a-f0-9]{24}',key) or not re.fullmatch('[a-f0-9]{64}',device['key_hash']) or type(device['enabled']) is not bool or type(device['require_login']) is not bool:raise AccessError('PC non valido.')
            aliases=device.get('key_aliases',[])
            if not isinstance(aliases,list) or len(aliases)>128 or any(not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}',v) for v in aliases):raise AccessError('Alias PC non validi.')
            desktop_keys=device.get('desktop_keys',{})
            if not isinstance(desktop_keys,dict) or len(desktop_keys)>129 or any(k not in [device['key_hash'],*aliases] or not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}',v) for k,v in desktop_keys.items()):raise AccessError('Identita desktop non valida.')
            identity_hashes.extend([device['key_hash'],*aliases])
            text(device['name']);acl(device['acl']);
            if type(device.get('meet_self_only',False)) is not bool or type(device.get('plates_enabled',False)) is not bool:raise AccessError('Impostazione Meet non valida.')
            view_id=device.get('view_profile_id','');assignment=device.get('view_assignment','')
            if not isinstance(view_id,str) or not isinstance(assignment,str) or view_id and (profiles.get(view_id,{}).get('kind')!='view' or not re.fullmatch('[a-f0-9]{32}',assignment)) or not view_id and assignment:raise AccessError('Vista della postazione non valida.')
            if not RESOURCE.fullmatch('meet:'+device['stream']):raise AccessError('Canale PC non valido.')
            if device['user_id'] and device['user_id'] not in data['users']:raise AccessError('Utente PC non valido.')
        if len(identity_hashes)>4096 or len(identity_hashes)!=len(set(identity_hashes)):raise AccessError('Identita PC sovrapposte.')
        logins=set()
        for key,user in data['users'].items():
            if user['id']!=key or not re.fullmatch('[a-f0-9]{24}',key) or type(user['enabled']) is not bool or not re.fullmatch('[a-z0-9_.-]{1,64}',user['login']) or user['login'] in logins:raise AccessError('Utente non valido.')
            if type(user.get('plates_enabled',False)) is not bool:raise AccessError('Impostazione targhe non valida.')
            if type(user.get('access_admin',False)) is not bool or user.get('access_admin',False) and not user['password_hash']:raise AccessError('Un amministratore deve avere una password personale.')
            logins.add(user['login']);text(user['name']);acl(user['acl'])
            if user['password_hash'] and not re.fullmatch(r'[a-f0-9]{32}:[a-f0-9]{64}',user['password_hash']):raise AccessError('Utente non valido.')
    def save(self,data,bump=True):
        if self.fault:raise AccessError('Registro accessi non leggibile: ripristinare il file protetto sul server.')
        if bump:data['revision']+=1
        self.validate(data);self.path.parent.mkdir(exist_ok=True,parents=True);temp=self.path.with_name(self.path.name+'.'+secrets.token_hex(8)+'.tmp')
        try:
            temp.touch(exist_ok=False);self.protect(temp)
            with temp.open('w',encoding='utf-8',newline='\n') as out:json.dump(data,out,ensure_ascii=True);out.flush();os.fsync(out.fileno())
            os.replace(temp,self.path);self.data=data;self.persisted=self.clock()
        finally:temp.unlink(missing_ok=True)
    def device(self,token):
        if not isinstance(token,str) or not TOKEN.fullmatch(token):return None
        hashed=digest(token)
        return next((d for d in self.data['devices'].values() if any(hmac.compare_digest(v,hashed) for v in [d['key_hash'],*d.get('key_aliases',[])])),None)
    def session(self,token,touch=False):
        if self.fault or not isinstance(token,str) or not TOKEN.fullmatch(token):return None
        session=self.sessions.get(digest(token));now=self.clock()
        if not session or now-session['started']>12*3600:return None
        if now-session['last']>120:session['approval']='expired'
        if touch:session['last']=now
        return session
    def desktop_identity(self,session,pc_token,desktop_token=None,*,issue=False):
        """A separate native credential survives restarts; camera/user policy still applies."""
        with self.lock:
            device=self.device(pc_token)
            if not device or not session or self.sessions.get(session['id']) is not session or session['pc_id']!=device['id']:raise AccessError('Registrare o ricollegare il PC.')
            pc_hash=digest(pc_token);expected=device.get('desktop_keys',{}).get(pc_hash,'')
            valid=isinstance(desktop_token,str) and bool(TOKEN.fullmatch(desktop_token)) and hmac.compare_digest(expected,digest(desktop_token))
            if issue:
                desktop_token=secrets.token_urlsafe(32);data=deepcopy(self.data)
                data['devices'][device['id']].setdefault('desktop_keys',{})[pc_hash]=digest(desktop_token)
                self.save(data,False)
            if valid or issue:session['desktop']=True
            return desktop_token if issue else valid

    def new_session(self,device,user_id='',*,desktop=False):
        now=self.clock()
        for key,session in list(self.sessions.items()):
            if now-session['last']>12*3600:self.sessions.pop(key,None)
        if len(self.sessions)>=4096:raise AccessError('Troppe connessioni: riprovare tra poco.')
        token=secrets.token_urlsafe(32);key=digest(token)
        self.sessions[key]={'desktop':bool(desktop),'id':key,'pc_id':device['id'],'user_id':user_id,'auth_tag':digest(self.data['users'][user_id]['password_hash']) if user_id else '', 'started':now,'last':now,'approval':'approved' if self.data['mode']=='automatic' or user_id and self.data['users'][user_id].get('access_admin',False) else 'pending'}
        return token,self.sessions[key]
    def connect(self,pc_token,session_token,name,ip):
        with self.lock:
            if self.fault:raise AccessError('Registro accessi non leggibile sul server.')
            device=self.device(pc_token);new_pc=None;new_session=None;now=self.clock()
            if device is None:
                if len(self.data['devices'])>=2000:raise AccessError('Registro PC pieno: rivolgersi al server.')
                pc_token=secrets.token_urlsafe(32);new_pc=pc_token;key=secrets.token_hex(12);name=text(name or 'PC senza nome')
                slug=re.sub('[^a-z0-9_-]','_',name.lower())[:50] or 'pc'
                device={'id':key,'key_hash':digest(pc_token),'name':name,'stream':'cam-'+slug+'-'+key[:8],'enabled':True,'plates_enabled':False,'require_login':False,'user_id':'','acl':None,'first_seen':stamp(),'last_seen':stamp(),'last_ip':ip,'last_user_id':''}
                data=deepcopy(self.data);data['devices'][key]=device;self.save(data,False)
            session=self.session(session_token)
            if not session or session['pc_id']!=device['id'] or session['approval']=='expired':
                new_session,session=self.new_session(device)
            session['last']=now;device['last_seen']=stamp();device['last_ip']=ip
            if session['user_id']:device['last_user_id']=session['user_id']
            if now-self.persisted>30:self.save(deepcopy(self.data),False)
            return session,new_pc,new_session
    def subject(self,session):
        device=self.data['devices'].get(session['pc_id']) if session else None
        user=self.data['users'].get(session['user_id'] or device.get('user_id','')) if device and session else None
        return device,user
    def state(self,session):
        if self.fault:return 'unavailable'
        if not session:return 'unregistered'
        if self.clock()-session['last']>120 or self.clock()-session['started']>12*3600:return 'expired'
        device,user=self.subject(session)
        if not device or not device['enabled'] or user is not None and not user['enabled']:return 'blocked'
        if session['user_id'] and (not user or session.get('auth_tag')!=digest(user['password_hash'])):return 'login_required'
        if session['approval']!='approved':return session['approval']
        if (self.data['require_login'] or device['require_login']) and not session['user_id']:return 'login_required'
        return 'allowed'
    def policies(self,session):
        device,user=self.subject(session)
        explicit=[a for a in (device.get('acl') if device else None,user.get('acl') if user else None) if a is not None]
        return explicit or [self.data['default_acl']]
    def plates_enabled(self,session):
        if self.state(session)!='allowed':return False
        device,user=self.subject(session)
        return bool(device.get('plates_enabled',False) or user and user.get('plates_enabled',False))
    def permits(self,session,resource,action):
        if action not in RIGHTS or not isinstance(resource,str) or not RESOURCE.fullmatch(resource) or self.state(session)!='allowed':return False
        device,user=self.subject(session)
        if resource.startswith('meet:') and device.get('meet_self_only',False):
            if resource!='meet:'+device['stream'] or action!='view':return False
            user_acl=user.get('acl') if user else None
            return user_acl is None or 'view' in user_acl['cameras'].get(resource,user_acl['all'])
        return all(action in a['cameras'].get(resource,a['all']) and 'view' in a['cameras'].get(resource,a['all']) for a in self.policies(session))
    def owner(self,token):
        with self.lock:
            session=self.session(token)
            return session['id'] if session else ''
    def is_manager(self,session):
        if not session or self.sessions.get(session['id']) is not session or not session['user_id'] or self.state(session)!='allowed':return False
        _,user=self.subject(session)
        return bool(user and user.get('access_admin',False) and user['password_hash'])
    def setup_available(self):
        return not self.fault and not self.data.get('admin_setup_complete',False) and not any(u.get('access_admin',False) for u in self.data['users'].values())
    def prepare_admin_setup(self):
        with self.lock:
            if not self.setup_available():raise AccessError('Il primo amministratore e gia configurato.')
            path=self.path.with_name('admin_setup.txt');setup=self.data.get('admin_setup')
            if path.exists():self.protect(path)
            if setup and setup['expires']>self.clock() and path.is_file():return
            token=secrets.token_urlsafe(32);temp=path.with_name(path.name+'.'+secrets.token_hex(8)+'.tmp')
            try:
                temp.touch(exist_ok=False);self.protect(temp)
                with temp.open('w',encoding='utf-8',newline='\n') as out:
                    out.write('LocalCamHub - codice monouso per il primo amministratore\n\n'+token+'\n\nValido un ora dalla preparazione. Non condividere questo file.\n');out.flush();os.fsync(out.fileno())
                os.replace(temp,path)
                data=deepcopy(self.data);data['admin_setup']={'hash':digest(token),'expires':int(self.clock()+3600)}
                try:self.save(data)
                except (OSError,AccessError):path.unlink(missing_ok=True);raise
            finally:temp.unlink(missing_ok=True)
    def clear_admin_setup_file(self):
        try:self.path.with_name('admin_setup.txt').unlink(missing_ok=True)
        except OSError:pass  # Il codice consumato e comunque invalidato nel registro.
    def bootstrap_admin(self,session,body,ip):
        with self.lock:
            if not session or self.sessions.get(session['id']) is not session or self.state(session) in ('expired','blocked','unavailable'):raise AccessError('Registrare o ricollegare il PC.')
            if not self.setup_available():raise AccessError('Il primo amministratore e gia configurato.')
            now=self.clock();key=(ip,'setup');self.attempts={k:v for k,v in self.attempts.items() if now-v[0]<300};start,count=self.attempts.get(key,(now,0))
            if count>=5 or len(self.attempts)>2000:raise AccessError('Troppi tentativi: attendere cinque minuti.')
            self.attempts[key]=(start,count+1);setup=self.data.get('admin_setup');code=body.get('code')
            if not isinstance(code,str) or not TOKEN.fullmatch(code) or not setup or setup['expires']<=now or not hmac.compare_digest(digest(code),setup['hash']):raise AccessError('Codice di attivazione non valido o scaduto.')
            self.administer({'action':'user','revision':self.data['revision'],'name':body.get('name'),'login':body.get('login'),'password':body.get('password'),'enabled':True,'access_admin':True,'acl':None})
            user=next(u for u in self.data['users'].values() if u['login']==str(body['login']).strip().casefold())
            device=self.data['devices'][session['pc_id']];token,new=self.new_session(device,user['id'],desktop=session.get('desktop',False));self.sessions.pop(session['id'],None);self.attempts.pop(key,None);self.clear_admin_setup_file()
            return token,new
    def assigned_view(self,session):
        with self.lock:
            if self.state(session)!='allowed':return None
            device,_=self.subject(session);item=self.data.get('profiles',{}).get(device.get('view_profile_id',''))
            if not item or item['kind']!='view':return None
            value=filter_view(item['value'],lambda n:self.permits(session,'ip:'+n[7:].rsplit('-',1)[0] if n.startswith('cam-ip-') else 'meet:'+n,'view'))
            revision=digest(json.dumps({'pc':device['id'],'assignment':device['view_assignment'],'profile':item['id'],'value':value},sort_keys=True))
            return {'profile_id':item['id'],'name':item['name'],'revision':revision,'value':value}
    def own_status(self,session,admin=False):
        if admin:return {'state':'allowed','admin':True,'can_manage_access':True,'setup_available':self.setup_available(),'signed_in':False,'revision':'server','name':'Server','user':'','stream':''}
        device,user=self.subject(session);state=self.state(session)
        manager=self.is_manager(session)
        fingerprint={'plates_enabled':self.plates_enabled(session),'meet_self_only':device.get('meet_self_only',False) if device else False,'manager':manager,'session':session['id'] if session else '', 'state':state,'policies':self.policies(session) if session else [],'user':user['id'] if user else ''}
        return {'state':state,'admin':False,'can_manage_access':manager,'setup_available':self.setup_available(),'signed_in':bool(session and session['user_id']),'revision':digest(json.dumps(fingerprint,sort_keys=True)),'name':device['name'] if device else '', 'user':user['name'] if user else '', 'stream':device['stream'] if device else '', 'view_assignment':self.assigned_view(session)}
    def login(self,session,login,password,ip):
        with self.lock:
            if not session or self.sessions.get(session['id']) is not session or self.state(session) in ('expired','blocked','unavailable'):raise AccessError('Registrare o ricollegare il PC.')
            now=self.clock();key=(ip,'login')
            self.attempts={k:v for k,v in self.attempts.items() if now-v[0]<300}
            start,count=self.attempts.get(key,(now,0))
            if count>=5 or len(self.attempts)>2000:raise AccessError('Troppi tentativi: attendere cinque minuti.')
            self.attempts[key]=(start,count+1)
            user=next((u for u in self.data['users'].values() if u['login']==str(login).strip().casefold()),None)
            stored=user['password_hash'] if user and user['password_hash'] else '00'*16+':'+'00'*32
            matched=password_matches(password,stored)
            if not matched or not user or not user['enabled']:raise AccessError('Utente o password non validi.')
            self.attempts.pop(key,None);device=self.data['devices'][session['pc_id']]
            token,new=self.new_session(device,user['id'],desktop=session.get('desktop',False));self.sessions.pop(session['id'],None)
            device['last_user_id']=user['id'];self.save(deepcopy(self.data),False)
            return token,new
    def logout(self,session):
        with self.lock:
            if not session:raise AccessError('Connessione scaduta.')
            token,new=self.new_session(self.data['devices'][session['pc_id']],desktop=session.get('desktop',False));self.sessions.pop(session['id'],None);return token,new
    def merge_devices(self,data,body):
        """Unione amministrativa esplicita; identita e impostazioni scelte separatamente."""
        keep_id=body.get('keep');duplicate_id=body.get('duplicate');sources=body.get('sources')
        if not isinstance(keep_id,str) or not isinstance(duplicate_id,str) or keep_id==duplicate_id or keep_id not in data['devices'] or duplicate_id not in data['devices']:raise AccessError('Scegliere due PC diversi ancora presenti nel registro.')
        categories={'name':('name',),'permissions':('acl','meet_self_only','plates_enabled'),'access':('enabled','require_login','user_id'),'view':('view_profile_id','view_assignment')}
        if not isinstance(sources,dict) or set(sources)!=set(categories) or any(not isinstance(v,str) or v not in (keep_id,duplicate_id) for v in sources.values()):raise AccessError('Scegliere da quale dei due PC conservare ogni impostazione.')
        keep=data['devices'][keep_id];duplicate=data['devices'][duplicate_id]
        originals={keep_id:deepcopy(keep),duplicate_id:deepcopy(duplicate)}
        for category,fields in categories.items():
            source=originals[sources[category]]
            for key in fields:
                if key in source:keep[key]=deepcopy(source[key])
                else:keep.pop(key,None)
        if keep.get('view_profile_id'):keep['view_assignment']=secrets.token_hex(16)
        keep['key_aliases']=keep.get('key_aliases',[])+[duplicate['key_hash']]+duplicate.get('key_aliases',[]);keep.setdefault('desktop_keys',{}).update(duplicate.get('desktop_keys',{}))
        if duplicate['last_seen']>keep['last_seen']:keep.update(last_seen=duplicate['last_seen'],last_ip=duplicate['last_ip'])
        del data['devices'][duplicate_id]
        old,new=duplicate['stream'],keep['stream']
        def remap_acl(policy):
            if policy is None or old==new:return
            cameras=policy['cameras'];previous=cameras.pop('meet:'+old,None)
            if previous is not None:
                target=cameras.get('meet:'+new,previous)
                cameras['meet:'+new]=[right for right in RIGHTS if right in target and right in previous]
        def remap_view(value):
            def frames(items,key=None):
                result=[];seen=set()
                for item in items:
                    name=item[key] if key else item;name=new if name==old else name
                    if name not in seen:result.append({**item,key:name} if key else name);seen.add(name)
                return result
            for key in ('selected','featured'):value[key]=frames(value[key])
            for group in value.get('panel',{}).get('groups',[]):group['cameras']=frames(group['cameras'],'name')
            for key,items in value.get('tabs',{}).items():value['tabs'][key]=frames(items,'name')
        remap_acl(data['default_acl'])
        for subject in (*data['devices'].values(),*data['users'].values()):remap_acl(subject['acl'])
        for item in data.get('profiles',{}).values():
            if item['kind']=='permissions':remap_acl(item['value'])
            else:remap_view(item['value'])
        self.validate(data)
        # La copia viene protetta prima di scriverci i dati; un errore blocca l'unione.
        backup=self.path.with_name(self.path.stem+'.before-pc-merge-'+secrets.token_hex(16)+'.json')
        backup.touch(exist_ok=False);self.protect(backup)
        with backup.open('w',encoding='utf-8') as out:json.dump(self.data,out,ensure_ascii=True);out.flush();os.fsync(out.fileno())

    def administer(self,body,actor=None):
        with self.lock:
            if actor is not None and not self.is_manager(actor):raise AccessError('Accesso amministratore scaduto o revocato.')
            if not isinstance(body,dict):raise AccessError('Richiesta non valida.')
            action=body.get('action');data=deepcopy(self.data)
            if body.get('revision')!=data['revision']:raise AccessError('Il pannello è cambiato: rileggere prima di salvare.')
            if action=='settings':
                if body.get('mode') not in ('automatic','manual') or type(body.get('require_login')) is not bool:raise AccessError('Modalità non valida.')
                data['mode']=body['mode'];data['require_login']=body['require_login'];data['default_acl']=acl(body.get('acl'),False)
                for key in ('web_require_login','server_require_login'):
                    if key in body:
                        if type(body[key]) is not bool:raise AccessError('Regola accesso non valida.')
                        data[key]=body[key]
            elif action=='user':
                key=body.get('id') or secrets.token_hex(12);old=data['users'].get(key)
                if body.get('id') and old is None:raise AccessError('Utente non trovato.')
                login=text(body.get('login'),64).casefold()
                if not re.fullmatch('[a-z0-9_.-]{1,64}',login) or any(u['login']==login and u['id']!=key for u in data['users'].values()):raise AccessError('Nome utente già usato o non valido.')
                if type(body.get('enabled')) is not bool:raise AccessError('Stato non valido.')
                hashed=password_hash(body['password']) if body.get('password') else old['password_hash'] if old else ''
                manager=body.get('access_admin',old.get('access_admin',False) if old else False)
                if type(manager) is not bool or manager and not hashed:raise AccessError('Un amministratore deve avere una password personale.')
                plate_access=body.get('plates_enabled',old.get('plates_enabled',False) if old else False)
                if type(plate_access) is not bool:raise AccessError('Impostazione targhe non valida.')
                data['users'][key]={'plates_enabled':plate_access,'access_admin':manager,'id':key,'name':text(body.get('name')),'login':login,'enabled':body['enabled'],'acl':acl(body.get('acl')),'password_hash':hashed}
            elif action=='pc':
                device=data['devices'].get(body.get('id'))
                if not device:raise AccessError('PC non trovato.')
                if type(body.get('enabled')) is not bool or type(body.get('require_login')) is not bool or body.get('user_id','') not in ('',*data['users']):raise AccessError('Impostazioni PC non valide.')
                plate_access=body.get('plates_enabled',device.get('plates_enabled',False))
                if type(plate_access) is not bool:raise AccessError('Impostazione targhe non valida.')
                device.update(plates_enabled=plate_access,name=text(body.get('name')),enabled=body['enabled'],require_login=body['require_login'],user_id=body.get('user_id',''),acl=acl(body.get('acl')))
                if 'meet_self_only' in body:
                    if type(body['meet_self_only']) is not bool:raise AccessError('Impostazione Meet non valida.')
                    device['meet_self_only']=body['meet_self_only']
                if 'view_profile_id' in body:
                    view_id=body['view_profile_id']
                    if not isinstance(view_id,str) or view_id and data.get('profiles',{}).get(view_id,{}).get('kind')!='view':raise AccessError('Profilo di vista non trovato.')
                    device.update(view_profile_id=view_id,view_assignment=secrets.token_hex(16) if view_id else '')
            elif action=='pc_merge':
                self.merge_devices(data,body)
            elif action=='profile':
                profiles=data.setdefault('profiles',{});key=body.get('id') or secrets.token_hex(12)
                if body.get('id') and key not in profiles:raise AccessError('Profilo non trovato.')
                item=profile({'id':key,'name':body.get('name'),'kind':body.get('kind'),'value':body.get('value')})
                if any(v['name'].casefold()==item['name'].casefold() and v['kind']==item['kind'] and k!=key for k,v in profiles.items()):raise AccessError('Nome già usato per questo tipo di profilo.')
                profiles[key]=item
            elif action=='profile_delete':
                if body.get('id') not in data.get('profiles',{}):raise AccessError('Profilo non trovato.')
                del data['profiles'][body['id']]
                for device in data['devices'].values():
                    if device.get('view_profile_id')==body['id']:device.update(view_profile_id='',view_assignment='')
            elif action=='session':
                session=self.sessions.get(body.get('id'));decision=body.get('decision')
                if not session or decision not in ('approved','rejected','disconnected'):raise AccessError('Connessione scaduta o decisione non valida.')
                # Salva prima della modifica in memoria: un errore disco non deve applicare una decisione a meta'.
                self.save(data);session['approval']=decision;return
            else:raise AccessError('Operazione non valida.')
            if any(u.get('access_admin',False) for u in data['users'].values()):data['admin_setup_complete']=True;data.pop('admin_setup',None)
            if actor is not None and not any(u.get('access_admin',False) and u['enabled'] for u in data['users'].values()):raise AccessError('Conservare almeno un amministratore abilitato. Il recupero resta disponibile sul server.')
            self.save(data)
            if action=='pc_merge':
                for session in self.sessions.values():
                    if session['pc_id'] in (body['keep'],body['duplicate']):session['approval']='expired'
            if data.get('admin_setup_complete',False):self.clear_admin_setup_file()
    def snapshot(self):
        with self.lock:
            if self.fault:raise AccessError('Registro accessi non leggibile: ripristinare il file protetto sul server.')
            users=[{k:v for k,v in u.items() if k!='password_hash'}|{'has_password':bool(u['password_hash']),'access_admin':u.get('access_admin',False)} for u in self.data['users'].values()]
            devices=[{k:v for k,v in d.items() if k not in ('key_hash','key_aliases','desktop_keys')} for d in self.data['devices'].values()]
            sessions=[]
            for session in self.sessions.values():
                if self.clock()-session['last']>120:continue
                device,user=self.subject(session)
                if device:sessions.append({'id':session['id'],'pc_id':device['id'],'pc_name':device['name'],'user':user['name'] if user else '', 'state':self.state(session),'started':datetime.fromtimestamp(session['started'],timezone.utc).isoformat(),'last':datetime.fromtimestamp(session['last'],timezone.utc).isoformat()})
            return {'revision':self.data['revision'],'mode':self.data['mode'],'require_login':self.data['require_login'],'default_acl':self.data['default_acl'],'web_require_login':self.data.get('web_require_login',True),'server_require_login':self.data.get('server_require_login',False),'users':users,'devices':devices,'sessions':sessions,'profiles':deepcopy(list(self.data.get('profiles',{}).values()))}
