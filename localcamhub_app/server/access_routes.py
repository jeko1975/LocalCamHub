# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Accesso Meet: registrazione client, utenti, approvazioni e revoca dei peer attivi."""
import asyncio
import re
import ipaddress
import json
import math
import time
import uuid
import secrets
from copy import deepcopy
import aiohttp
from localcamhub_app.server import video_engine
from aiohttp import web
from localcamhub_app.server import access_registry as access
from localcamhub_app.server import branding_store as branding

class Service:
    def __init__(self,app,base,config,protect):
        self.app=app;self.config=config;self.registry=access.Registry(base/'access_registry.json',protect);self.resources={};self.closing=asyncio.Lock();self.login_slots=asyncio.Semaphore(2)
        self.branding=branding.Store(base/'branding_store.json',protect);self.branding_slots=asyncio.Semaphore(1)
        self.server_tickets={};self.server_pc_id=''
        app['access_service']=self
    def is_server(self,request):return request.remote in ('127.0.0.1','::1',self.config.get('ip'))
    def is_admin(self,request):
        return self.is_server(request) and (not self.registry.data.get('server_require_login',False) or self.registry.is_manager(self.session(request)))
    def needs_web_login(self,request,session):
        if session and session.get('user_id'):return False
        if self.is_server(request) and self.registry.data.get('server_require_login',False):return True
        return self.registry.data.get('web_require_login',True) and not (session and session.get('desktop'))
    def status(self,request,session,admin=False):
        result=self.registry.own_status(session,admin)
        needed=not admin and self.needs_web_login(request,session)
        result['web_login_required']=bool(needed)
        if needed and result['state']=='allowed':
            result.update(state='login_required',can_manage_access=False);result.pop('view_assignment',None)
        result['plates_enabled']=bool(session and self.registry.plates_enabled(session) and not needed)
        device,_=self.registry.subject(session)
        own_view=self.registry.assigned_view(session)
        result.update(pc_id=device['id'] if device else '',pc_name=device['name'] if device else '',view_profile_name=own_view['name'] if own_view else '')
        if admin:
            personal=self.registry.own_status(session)
            signed_in=personal['state']=='allowed' and personal['signed_in']
            result.update(view_assignment=personal.get('view_assignment'),signed_in=signed_in,user=personal['user'] if signed_in else '',revision='server:'+personal['revision']+':plates:'+str(result['plates_enabled']))
        return result
    def server_identity(self,initialize=True):
        """Initialize native server permissions once; later operator edits are preserved."""
        with self.registry.lock:
            path=self.registry.path.with_name('server_browser.json')
            def save_identity(identity):
                temporary=path.with_name(path.name+'.'+secrets.token_hex(8)+'.tmp')
                try:
                    temporary.touch(exist_ok=False);self.registry.protect(temporary)
                    temporary.write_text(json.dumps(identity),encoding='utf-8');temporary.replace(path)
                finally:temporary.unlink(missing_ok=True)
            if path.exists():
                if path.is_symlink() or path.is_junction() or path.stat().st_size>4096:raise access.AccessError('Identita browser server non valida.')
                self.registry.protect(path);identity=json.loads(path.read_text(encoding='utf-8-sig'))
                if not isinstance(identity,dict) or set(identity)!={'version','pc','pc_id'} or type(identity['version']) is not int or identity['version'] not in (1,2) or not isinstance(identity['pc'],str) or not access.TOKEN.fullmatch(identity['pc']) or not isinstance(identity['pc_id'],str) or not re.fullmatch('[a-f0-9]{24}',identity['pc_id']):raise access.AccessError('Identita browser server non valida.')
                if not initialize and identity['version']!=2:raise access.AccessError('Identita server da inizializzare dalla sua icona.')
                device=self.registry.device(identity['pc']);target=self.registry.data['devices'].get(identity['pc_id'])
                if not target or device and device['id']!=target['id']:raise access.AccessError('Profilo browser server non disponibile.')
                if device is None:
                    if target.get('last_ip') not in (self.config['ip'],'127.0.0.1','::1'):raise access.AccessError('Il profilo scelto non appartiene al server.')
                    data=deepcopy(self.registry.data);target=data['devices'][identity['pc_id']]
                    target['key_aliases']=[*target.get('key_aliases',[]),access.digest(identity['pc'])]
                    self.registry.save(data)
            else:
                if not initialize:raise access.AccessError('Identita server da inizializzare dalla sua icona.')
                session,pc,_=self.registry.connect(None,None,'Server',self.config['ip'])
                identity={'version':1,'pc':pc,'pc_id':session['pc_id']};save_identity(identity)
            if identity['version']==1:
                if not initialize:raise access.AccessError('Identita server da inizializzare dalla sua icona.')
                backup=self.registry.path.with_name(self.registry.path.stem+'.before-server-permissions-'+secrets.token_hex(16)+'.json')
                backup.touch(exist_ok=False);self.registry.protect(backup)
                backup.write_text(json.dumps(self.registry.data),encoding='utf-8')
                device=self.registry.data['devices'][identity['pc_id']]
                self.registry.administer({'revision':self.registry.data['revision'],'action':'pc','id':device['id'],'name':device['name'],'enabled':device['enabled'],'require_login':device['require_login'],'user_id':device.get('user_id',''),'plates_enabled':True,'acl':{'all':list(access.RIGHTS),'cameras':{}}})
                identity['version']=2;save_identity(identity)
            self.server_pc_id=identity['pc_id'];return identity
    def enrollment_pc(self,request,token):
        """An unregistered browser on this server reuses its protected identity.

        Other network PCs and already known identities keep their own rules.
        Never trust a supplied name or forwarded address to identify a PC.
        """
        with self.registry.lock:
            if self.is_server(request) and self.registry.device(token) is None and (self.server_pc_id or self.registry.path.with_name('server_browser.json').exists()):
                return self.server_identity(initialize=False)['pc']
            return token
    def admit_native_server(self,request,session):
        if session and session['pc_id']==self.server_pc_id and self.is_server(request) and session['approval']=='pending':session['approval']='approved'
    async def server_page(self):
        """Native tray handoff: stable protected PC identity, never a personal login."""
        with self.registry.lock:
            identity=self.server_identity()
            now=time.monotonic();self.server_tickets={k:v for k,v in self.server_tickets.items() if v['expires']>now}
            if len(self.server_tickets)>=16:self.server_tickets.pop(next(iter(self.server_tickets)))
            ticket=secrets.token_urlsafe(32);self.server_tickets[access.digest(ticket)]={'pc':identity['pc'],'expires':now+90}
            return 'https://'+self.config['ip']+':'+str(self.config['port'])+'/video.html#server_open='+ticket
    async def server_open(self,request):
        self.origin(request)
        if not self.is_server(request):raise web.HTTPForbidden(text='Apertura disponibile solo sul server.')
        body=await self.body(request);ticket=body.get('ticket')
        if not isinstance(ticket,str) or not access.TOKEN.fullmatch(ticket):raise web.HTTPForbidden(text='Apertura del servizio scaduta: riaprire dalla sua icona.')
        with self.registry.lock:
            grant=self.server_tickets.pop(access.digest(ticket),None)
            if not grant or grant['expires']<=time.monotonic():raise web.HTTPForbidden(text='Apertura del servizio scaduta: riaprire dalla sua icona.')
            session,_,token=self.registry.connect(grant['pc'],request.cookies.get(access.SESSION_COOKIE),'Server',self.config['ip'])
            self.admit_native_server(request,session)
            local=not self.registry.data.get('server_require_login',False) or self.registry.is_manager(session)
            return self.cookies(web.json_response(self.status(request,session,local),headers={'Cache-Control':'no-store'}),grant['pc'],token or request.cookies.get(access.SESSION_COOKIE))
    async def desktop_connect(self,request):
        # Browser POSTs carry Origin. Native enrollment follows the existing PC policy.
        if request.headers.get('Origin') is not None or request.headers.get('Sec-Fetch-Site') is not None:raise web.HTTPForbidden(text='Usare il client installato.')
        if request.content_type!='application/json' or request.content_length and request.content_length>8192:raise web.HTTPBadRequest(text='Richiesta client non valida.')
        try:
            body=await request.json()
            if not isinstance(body,dict) or set(body)-{'name','pc','session'}:raise ValueError()
            pc_identity=self.enrollment_pc(request,body.get('pc'))
            session,pc,token=self.registry.connect(pc_identity,body.get('session'),body.get('name','PC'),request.remote or '')
            pc=pc or pc_identity
            desktop=self.registry.desktop_identity(session,pc,issue=True)
            return web.json_response({'pc':pc or body.get('pc'),'session':token or body.get('session'),'desktop':desktop,'cookies':{'pc':access.PC_COOKIE,'session':access.SESSION_COOKIE},'status':self.status(request,session)},headers={'Cache-Control':'no-store'})
        except (ValueError,OSError):raise web.HTTPBadRequest(text='Registrazione client non disponibile.') from None
    def recover_desktop(self,request,session):
        """Consume an operator-created, short-lived grant for this existing PC only."""
        if not session or session.get('desktop') or self.is_server(request):return None
        if request.headers.get('Origin') not in (None,'https://'+request.host):return None
        if request.headers.get('Sec-Fetch-Site') not in (None,'none','same-origin'):return None
        with self.registry.lock:
            if self.registry.state(session)!='allowed':return None
            pc=request.cookies.get(access.PC_COOKIE);device=self.registry.device(pc)
            if not device or session['pc_id']!=device['id']:return None
            path=self.registry.path.with_name('desktop_recovery.json')
            claimed=None
            try:
                if path.is_symlink() or path.is_junction() or path.stat().st_size>4096:return None
                grant=json.loads(path.read_text(encoding='utf-8-sig'))
                if not isinstance(grant,dict) or set(grant)!={'schema','pc_id','address','created_at','expires_at'}:return None
                start,end=grant['created_at'],grant['expires_at'];now=time.time()
                if type(grant['schema']) is not int or grant['schema']!=1:return None
                if any(type(n) not in (int,float) or not math.isfinite(n) for n in (start,end)):return None
                if not start<=now<end or not 0<end-start<=1800:return None
                address=ipaddress.IPv4Address(grant['address'])
                if not address.is_private or address.is_loopback or address.is_unspecified or address.is_multicast:return None
                if str(address)!=request.remote or grant['pc_id']!=device['id']:return None
                self.registry.protect(path)
                claimed=path.with_name(path.name+'.consumed-'+uuid.uuid4().hex)
                path.rename(claimed)
                return self.registry.desktop_identity(session,pc,issue=True)
            except (OSError,ValueError,TypeError,access.AccessError):return None
            finally:
                if claimed is not None:
                    try:claimed.unlink(missing_ok=True)
                    except OSError:pass
    @staticmethod
    def desktop_cookie(response,token):
        if token:response.set_cookie(access.DESKTOP_COOKIE,token,path='/',secure=True,httponly=True,samesite='Strict',max_age=365*24*3600)
        return response
    def can_manage(self,request):
        if self.is_admin(request):return True
        with self.registry.lock:return self.registry.is_manager(self.session(request))
    def origin(self,request):
        if request.headers.get('Origin')!='https://'+request.host:raise web.HTTPForbidden(text='Origine non autorizzata.')
    def session(self,request):
        with self.registry.lock:
            session=self.registry.session(request.cookies.get(access.SESSION_COOKIE))
            device=self.registry.device(request.cookies.get(access.PC_COOKIE))
            if not session or not device or session['pc_id']!=device['id']:return None
            self.registry.desktop_identity(session,request.cookies.get(access.PC_COOKIE),request.cookies.get(access.DESKTOP_COOKIE))
            return session
    def owner(self,request):
        if self.is_admin(request):return 'server'
        session=self.session(request)
        return session['id'] if session else ''
    @staticmethod
    def resource(name):return 'ip:'+name[7:].rsplit('-',1)[0] if name.startswith('cam-ip-') else 'meet:'+name
    def plates_enabled(self,request):
        with self.registry.lock:
            session=self.session(request)
            return self.registry.plates_enabled(session) and (self.is_admin(request) or not self.needs_web_login(request,session))
    def allowed(self,request,resource,action='view'):
        if action=='plates':
            with self.registry.lock:return self.plates_enabled(request) and self.registry.permits(self.session(request),resource,'recordings')
        if self.is_admin(request):return True
        with self.registry.lock:return not self.needs_web_login(request,self.session(request)) and self.registry.permits(self.session(request),resource,action)
    def require(self,request,resource=None,action='view'):
        if action=='plates':
            if not resource or not self.allowed(request,resource,'plates'):raise web.HTTPForbidden(text='Targhe riconosciute non abilitate per questo utente o PC, oppure telecamera non consentita.')
            return
        if self.is_admin(request):return
        with self.registry.lock:
            session=self.session(request);state=self.status(request,session)['state']
            if state!='allowed':raise web.HTTPForbidden(text={'pending':'Collegamento in attesa di accettazione sul server.','rejected':'Collegamento rifiutato dal server.','blocked':'Accesso disabilitato dal server.','login_required':'Accesso utente richiesto.','disconnected':'Collegamento chiuso dal server.'}.get(state,'Registrare o ricollegare il PC per accedere.'))
            if resource and not self.registry.permits(session,resource,action):raise web.HTTPForbidden(text='Permesso non concesso per questa telecamera.')
    def require_owner(self,request,owner,resource,action):
        if not self.is_admin(request) and (not owner or owner!=self.owner(request)):raise web.HTTPForbidden(text='Operazione di un altro collegamento.')
        self.require(request,resource,action)
    def can_publish(self,request,name):
        self.require(request)
        if self.is_admin(request):return
        device,_=self.registry.subject(self.session(request))
        if not device or name!=device['stream']:raise web.HTTPForbidden(text='Questa webcam appartiene a un altro PC.')
    def track(self,request,resource,name,mode,headers):
        self.resources[resource]={'owner':self.owner(request),'resource':self.resource(name),'name':name,'mode':mode,'headers':{'If-Match':v for k,v in headers.items() if k.lower()=='etag'}}
    def owns(self,request,resource):
        current=self.resources.get(resource)
        return self.is_admin(request) or current is not None and bool(current['owner']) and current['owner']==self.owner(request)
    def valid(self,item):
        if item['owner']=='server':return True
        with self.registry.lock:
            session=self.registry.sessions.get(item['owner'])
            if self.registry.state(session)!='allowed' or self.registry.data.get('web_require_login',True) and not (session.get('desktop') or session.get('user_id')):return False
            if item['mode']=='whip':
                device,_=self.registry.subject(session);return device['stream']==item['name']
            return self.registry.permits(session,item['resource'],'view')
    async def reconcile(self):
        if 'backend' not in self.app:return
        async with self.closing:
            for resource,item in list(self.resources.items()):
                if self.valid(item):continue
                try:
                    async with self.app['backend'].request('DELETE',video_engine.http(self.config,'webrtc_port')+resource,headers=item['headers'],allow_redirects=False) as response:
                        await response.read()
                        if response.status not in (200,204,404):continue
                except (OSError,asyncio.TimeoutError,aiohttp.ClientError):continue
                self.resources.pop(resource,None)
                if item['mode']=='whip':
                    self.app['active_audio'].discard(item['name']);self.app['publish_sessions'].pop(item['name'],None);self.app['pending_publish'].pop(item['name'],None)
    def cookies(self,response,pc=None,session=None):
        for name,value in ((access.PC_COOKIE,pc),(access.SESSION_COOKIE,session)):
            if value:response.set_cookie(name,value,path='/',secure=True,httponly=True,samesite='Strict',max_age=365*24*3600 if name==access.PC_COOKIE else None)
        return response
    async def body(self,request,limit=128*1024):
        self.origin(request)
        if request.content_length and request.content_length>limit:raise web.HTTPBadRequest(text='Richiesta troppo grande.')
        try:
            body=await request.json()
            if not isinstance(body,dict):raise ValueError()
            return body
        except (ValueError,TypeError):raise web.HTTPBadRequest(text='Richiesta non valida.') from None
    async def connect(self,request):
        body=await self.body(request)
        local=self.is_admin(request)
        try:
            pc_identity=self.enrollment_pc(request,request.cookies.get(access.PC_COOKIE))
            session,pc_cookie,session_cookie=self.registry.connect(pc_identity,request.cookies.get(access.SESSION_COOKIE),body.get('name','PC senza nome'),request.remote or '')
            pc_cookie=pc_cookie or pc_identity
        except (access.AccessError,OSError):
            if local:return web.json_response(self.status(request,None,True))
            raise web.HTTPServiceUnavailable(text='Registrazione PC non disponibile: verificare il registro protetto sul server.') from None
        self.admit_native_server(request,session)
        self.registry.desktop_identity(session,pc_cookie or request.cookies.get(access.PC_COOKIE),request.cookies.get(access.DESKTOP_COOKIE))
        desktop=self.recover_desktop(request,session)
        return self.desktop_cookie(self.cookies(web.json_response(self.status(request,session,local)),pc_cookie or request.cookies.get(access.PC_COOKIE),session_cookie),desktop)
    async def self_status(self,request):
        if self.is_admin(request):return web.json_response(self.status(request,self.session(request),True))
        session=self.session(request);desktop=self.recover_desktop(request,session)
        return self.desktop_cookie(web.json_response(self.status(request,session)),desktop)
    async def login(self,request):
        body=await self.body(request)
        if self.login_slots.locked():raise web.HTTPTooManyRequests(text='Accesso occupato: riprovare tra poco.')
        try:
            async with self.login_slots:
                token,session=await asyncio.to_thread(self.registry.login,self.session(request),body.get('login'),body.get('password'),request.remote or '')
        except access.AccessError as exc:raise web.HTTPForbidden(text=str(exc)) from None
        except OSError:raise web.HTTPServiceUnavailable(text='Registro accessi non disponibile.') from None
        await self.reconcile();return self.cookies(web.json_response(self.status(request,session)),session=token)
    async def logout(self,request):
        await self.body(request)
        try:token,session=self.registry.logout(self.session(request))
        except access.AccessError as exc:raise web.HTTPForbidden(text=str(exc)) from None
        await self.reconcile();return self.cookies(web.json_response(self.status(request,session)),session=token)
    async def admin_setup(self,request):
        body=await self.body(request)
        session=self.session(request)
        if not session:raise web.HTTPForbidden(text='Attendere il collegamento del PC prima di attivare un amministratore.')
        if self.login_slots.locked():raise web.HTTPTooManyRequests(text='Accesso occupato: riprovare tra poco.')
        try:
            async with self.login_slots:
                if body.get('action')=='prepare':
                    if self.registry.state(session) in ('expired','blocked','unavailable'):raise access.AccessError('PC non abilitato.')
                    await asyncio.to_thread(self.registry.prepare_admin_setup)
                    return web.json_response({'ready':True,'file':'admin_setup.txt'})
                if body.get('action')!='create':raise access.AccessError('Richiesta non valida.')
                token,session=await asyncio.to_thread(self.registry.bootstrap_admin,session,body,request.remote or '')
        except access.AccessError as exc:raise web.HTTPForbidden(text=str(exc)) from None
        except OSError:raise web.HTTPServiceUnavailable(text='Attivazione non disponibile: verificare il file protetto sul server.') from None
        await self.reconcile();return self.cookies(web.json_response(self.status(request,session)),session=token)
    async def catalog(self):
        items={}
        try:
            for key,row in self.app['access_camera_rows']().items():items['ip:'+key]={'id':'ip:'+key,'label':row['label'],'kind':'ip'}
            for device in self.registry.data['devices'].values():items['meet:'+device['stream']]={'id':'meet:'+device['stream'],'label':device['name'],'kind':'meet'}
            async with self.app['backend'].get(video_engine.http(self.config,'api_port')+'/v3/paths/list?itemsPerPage=1000') as response:
                if response.status==200:
                    for path in (await response.json()).get('items',[]):
                        name=path.get('name','')
                        if re.fullmatch(r'cam-[a-z0-9_-]{1,80}',name) and not name.startswith('cam-ip-'):items.setdefault('meet:'+name,{'id':'meet:'+name,'label':name[4:],'kind':'meet'})
        except (OSError,asyncio.TimeoutError,aiohttp.ClientError):pass
        return list(items.values())
    async def branding_settings(self,request):
        if request.method=='GET':return web.json_response(self.branding.snapshot())
        if not self.can_manage(request):raise web.HTTPForbidden(text='Accedi come amministratore per modificare nome e icona.')
        body=await self.body(request,800*1024)
        if self.branding_slots.locked():raise web.HTTPTooManyRequests(text='Salvataggio in corso: riprova tra poco.')
        try:
            async with self.branding_slots:result=await asyncio.to_thread(self.branding.update,body,lambda:self.can_manage(request))
        except PermissionError:raise web.HTTPForbidden(text='Accesso amministratore revocato.') from None
        except branding.BrandingError as exc:raise web.HTTPBadRequest(text=str(exc)) from None
        except OSError:raise web.HTTPServiceUnavailable(text='Impossibile salvare nome e icona sul server.') from None
        return web.json_response(result)
    async def branding_icon(self,request):
        raw=self.branding.icon()
        if raw is None:raise web.HTTPNotFound()
        return web.Response(body=raw,content_type='image/png')
    async def profiles(self,request):
        self.require(request)
        if request.method=='POST':
            local=self.is_admin(request);actor=None if local else self.session(request)
            if not self.can_manage(request) or not local and actor is None:raise web.HTTPForbidden(text='Accedi come amministratore per salvare profili condivisi.')
            body=await self.body(request)
            if body.get('action') not in ('profile','profile_delete') or body.get('action')=='profile' and body.get('kind')!='view':raise web.HTTPBadRequest(text='Operazione profilo non valida.')
            try:await asyncio.to_thread(self.registry.administer,body,actor=actor)
            except access.AccessError as exc:raise web.HTTPBadRequest(text=str(exc)) from None
            except OSError:raise web.HTTPServiceUnavailable(text='Impossibile salvare il profilo.') from None
        with self.registry.lock:
            self.require(request)
            result=[]
            for item in self.registry.data.get('profiles',{}).values():
                if item['kind']!='view':continue
                filtered=access.filter_view(item['value'],lambda n:self.allowed(request,self.resource(n)))
                result.append({**item,'value':filtered})
            return web.json_response({'revision':self.registry.data['revision'],'profiles':result,'can_manage':self.can_manage(request)})
    async def manage(self,request):
        local=self.is_admin(request);actor=None if local else self.session(request)
        if not local and actor is None or not self.can_manage(request):raise web.HTTPForbidden(text='Accedi con un amministratore per gestire utenti e PC.')
        if request.method=='POST':
            body=await self.body(request)
            try:await asyncio.to_thread(self.registry.administer,body,actor=actor)
            except access.AccessError as exc:raise web.HTTPBadRequest(text=str(exc)) from None
            except OSError:raise web.HTTPServiceUnavailable(text='Impossibile salvare il registro accessi protetto.') from None
            await self.reconcile()
            if body.get('action')=='pc_merge' and not self.can_manage(request):return web.json_response({'merged':True,'reauthenticate':True})
        try:result=self.registry.snapshot()
        except access.AccessError as exc:raise web.HTTPServiceUnavailable(text=str(exc)) from None
        result['cameras']=await self.catalog()
        if not self.can_manage(request):raise web.HTTPForbidden(text='Accesso amministratore revocato.')
        return web.json_response(result)
    def install(self):
        self.app.router.add_get('/api/access/branding',self.branding_settings);self.app.router.add_post('/api/access/branding',self.branding_settings);self.app.router.add_get('/api/access/branding/icon',self.branding_icon)
        self.app.router.add_post('/api/client/enroll',self.desktop_connect);self.app.router.add_post('/api/access/connect',self.connect);self.app.router.add_get('/api/access/self',self.self_status)
        self.app.router.add_post('/api/access/server-open',self.server_open)
        self.app.router.add_post('/api/access/admin-setup',self.admin_setup)
        self.app.router.add_post('/api/access/login',self.login);self.app.router.add_post('/api/access/logout',self.logout)
        self.app.router.add_get('/api/access/profiles',self.profiles);self.app.router.add_post('/api/access/profiles',self.profiles)
        self.app.router.add_get('/api/access/manage',self.manage);self.app.router.add_post('/api/access/manage',self.manage)
        async def context(app):
            async def loop():
                while True:
                    try:await self.reconcile()
                    except Exception:pass
                    await asyncio.sleep(2)
            task=asyncio.create_task(loop())
            try:yield
            finally:task.cancel();await asyncio.gather(task,return_exceptions=True)
        self.app.cleanup_ctx.append(context)
        return self
