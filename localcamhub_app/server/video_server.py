# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""LocalCamHub gateway. Runtime files are kept outside the source assets."""
from __future__ import annotations
from localcamhub_app.server import video_engine
import threading
import asyncio,configparser,hashlib,ipaddress,json,logging,os,re,sys,time
from pathlib import Path
from urllib.parse import urlsplit
from datetime import datetime,timedelta,timezone
import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from localcamhub_app.server import access_routes
from localcamhub_app.cameras import camera_feeds
from localcamhub_app.server import camera_routes
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.cameras import shared_account
from localcamhub_app.cameras import camera_autoconfig
from localcamhub_app.server import recording_routes
BASE=Path(os.environ.get('LOCALCAMHUB_DATA_DIR','data')).resolve()
LOG=logging.getLogger('localcamhub')
STREAM_RE=re.compile(r'^cam-[a-z0-9_-]{1,80}$')
def protect_private_key(path):
    """DACL protetta: nessun accesso ereditato dalla condivisione scripts."""
    if sys.platform != "win32":
        path.chmod(0o600);return
    import win32api, win32security, win32con
    token=win32security.OpenProcessToken(win32api.GetCurrentProcess(),win32con.TOKEN_QUERY)
    try:
        owner=win32security.GetTokenInformation(token,win32security.TokenUser)[0]
    finally:
        token.Close()
    acl=win32security.ACL()
    for sid in (win32security.ConvertStringSidToSid('S-1-5-18'),
                win32security.ConvertStringSidToSid('S-1-5-32-544'),owner):
        acl.AddAccessAllowedAce(win32security.ACL_REVISION,win32con.GENERIC_ALL,sid)
    win32security.SetNamedSecurityInfo(str(path),win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION|win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,None,acl,None)


def init_config(address, base=BASE, *, network="127.0.0.0/8", port=9443, rtc_port=8189, webrtc_port=8889, api_port=9997, rtsp_port=18554):
    address=str(ipaddress.IPv4Address(address))
    if not ipaddress.ip_address(address).is_private or ipaddress.ip_address(address).is_unspecified or ipaddress.ip_address(address).is_multicast:
        raise ValueError('Richiesto IP LAN privato del server Windows.')
    config_path=base/'server.json'
    if config_path.exists():
        config=json.loads(config_path.read_text('utf-8-sig'))
        if config['ip']!=address:
            raise ValueError('IP differente dalla configurazione esistente: rotazione certificato non automatica.')
        return config
    base.mkdir(parents=True,exist_ok=True)
    key_path=base/'server.key'
    # Il file nasce vuoto; si protegge PRIMA di scrivere materiale privato.
    if key_path.exists() or (base/'server.crt').exists():
        raise ValueError('Existing TLS material found without configuration; refusing to overwrite it.')
    key_path.touch(exist_ok=False)
    protect_private_key(key_path)
    key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'LocalCamHub LAN')])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now-timedelta(minutes=5)).not_valid_after(now+timedelta(days=365))
          .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]),False)
          .add_extension(x509.BasicConstraints(ca=False,path_length=None),True)
          .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),False)
          .sign(key,hashes.SHA256()))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    (base/'server.crt').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    config={'ip':address,'port':port,'rtc_port':rtc_port,'webrtc_port':webrtc_port,'api_port':api_port,'rtsp_port':rtsp_port,'lan_network':network,'max_cameras':20,'width':640,'height':480,'fps':20,'bitrate':800000}
    config_path.write_text(json.dumps(config,indent=2),encoding='utf-8')
    # API/signaling solo loopback. Solo la porta WebRTC UDP e il gateway HTTPS sono in LAN.
    mtx='''logLevel: info
logDestinations: [stdout]
api: yes
apiAddress: 127.0.0.1:9997
rtsp: no
rtmp: no
hls: no
srt: no
moq: no
playback: no
webrtc: yes
webrtcAddress: 127.0.0.1:8889
webrtcLocalUDPAddress: "'''+address+''':'''+str(rtc_port)+'''"
webrtcLocalTCPAddress: ""
webrtcIPsFromInterfaces: no
webrtcAdditionalHosts: ["'''+address+'''"]
webrtcICEServers2: []
authInternalUsers:
  - user: any
    pass:
    ips: [127.0.0.1, "'''+address+'''/32"]
    permissions:
      - action: publish
      - action: read
      - action: api
pathDefaults:
  record: no
paths:
  "~^cam-[a-z0-9_-]{1,80}$":
    source: publisher
'''
    (base/'mediamtx.yml').write_text(mtx,encoding='utf-8')
    video_engine.write_config(base,config)
    return config

def valid_stream(name):
    return bool(STREAM_RE.fullmatch(name))


def reject_audio_sdp(body):
    return bool(re.search(rb'(?m)^m=audio\s',body))


def make_app(config, base=BASE):
    @web.middleware
    async def policy(request,handler):
        if config.get('lan_network'):
            try:
                remote=ipaddress.ip_address(request.remote)
                if not remote.is_loopback and remote not in ipaddress.ip_network(config['lan_network']):
                    raise web.HTTPForbidden(text='Accesso consentito solo dalla LAN')
            except ValueError:
                raise web.HTTPForbidden(text='Indirizzo client non valido')
        try:
            response=await handler(request)
        except (aiohttp.ClientError,asyncio.TimeoutError):
            response=web.Response(status=503,text='Motore video non disponibile')
        except web.HTTPException as exc:
            response=web.Response(status=exc.status,text=exc.text,headers=exc.headers)
        name='cam-'+re.sub(r'[^a-z0-9_-]','_',request.query.get('name','pc').lower())[:70]
        service=app.get('access_service')
        if service and not service.is_admin(request):
            device,_=service.registry.subject(service.session(request))
            name=device['stream'] if device else ''
        microphone='(self)' if request.query.get('mode')=='camera' and name in app['audio_allowed'] else '()'
        response.headers['Permissions-Policy']='microphone='+microphone+', camera=(self), autoplay=(self), fullscreen=(self)'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Cache-Control']='no-store'
        return response
    app=web.Application(middlewares=[policy],client_max_size=1024*1024)
    app['config']=config
    # Snapshot: uno staging parziale non mescola HTML e script di due release.
    bundled=Path(__file__).resolve().parents[2]/'site'
    if not bundled.is_dir():bundled=Path(sys.prefix)/'share'/'localcamhub'/'site'
    site=base/'site' if (base/'site').is_dir() else bundled
    assets={name:(site/name).read_bytes() if (site/name).is_file() else b''
            for name in ('video.html','video.js','cameras.js','jsqr.js','updates.js','events.js','controls.js','controls.css','access.js','access.css','branding.js','logo.png','integrations.js','push.js','sw.js','manifest.webmanifest','icon-192.png','icon-512.png')}
    digest=hashlib.sha256(Path(sys.executable if getattr(sys,'frozen',False) else __file__).read_bytes())
    for name,body in sorted(assets.items()):
        digest.update(name.encode()+b'\0'+body+b'\0')
    ui_version=digest.hexdigest()
    assets['video.html']=assets['video.html'].replace(b'__LCH_UI_VERSION__',ui_version.encode())
    app['camera_feeds']=camera_feeds.Feeds(base,config)
    app['camera_lock']=asyncio.Lock()
    app['camera_applied']={}
    app['camera_revisions']={}
    app['last_good_camera_rows']={}
    app['camera_config_error']=False
    app['publish_lock']=asyncio.Lock()
    app['pending_publish']={}
    # Consenso del server e scelta del client sono separati; reset al riavvio.
    app['audio_allowed']=set()
    app['active_audio']=set()
    app['publish_sessions']={}
    app['engine_restart']=threading.Event()
    def refresh_settings():
        try:
            data=json.loads((base/'server.json').read_text('utf-8-sig'))
            limits={'width':(320,1280),'height':(240,720),'fps':(5,30),'bitrate':(150000,2000000)}
            for key,(low,high) in limits.items():
                value=data.get(key)
                if isinstance(value,int) and not isinstance(value,bool) and low<=value<=high: config[key]=value
        except (OSError,ValueError): pass

    async def session_ctx(app):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            app['backend']=session
            worker=asyncio.create_task(camera_sync())
            try: yield
            finally:
                worker.cancel()
                await asyncio.gather(worker,return_exceptions=True)
                app['camera_feeds'].close()
    app.cleanup_ctx.append(session_ctx)

    def camera_rows(strict=False):
        try:
            rows=ip_cameras.load(base/'ip_cameras.ini',config.get('lan_network','127.0.0.0/8'),config.get('ip',''))
            app['last_good_camera_rows']=rows;app['camera_config_error']=False
            return rows
        except (OSError,ValueError,configparser.Error):
            app['camera_config_error']=True
            if strict: raise web.HTTPServiceUnavailable(text='Configurazione telecamere IP non valida: controllare INI sul server.') from None
            return app['last_good_camera_rows']

    def admin(request,write=False):
        if request.remote not in ('127.0.0.1',config.get('ip')):
            raise web.HTTPForbidden(text='Aprire Configura telecamere dal browser sul server.')
        if write and request.headers.get('Origin')!='https://'+request.host:
            raise web.HTTPForbidden(text='Origine non autorizzata')

    app['access_camera_rows']=camera_rows
    access=access_routes.Service(app,base,config,protect_private_key).install()

    async def sync_once():
        async with app['camera_lock']:
            channels=ip_cameras.channels(camera_rows())
            desired={name:channel for name,channel in channels.items() if ip_cameras.connectable(channel)}
            applied=app['camera_applied']
            if desired:
                async with app['backend'].get(video_engine.http(config,'api_port')+'/v3/config/global/get') as response:
                    if response.status!=200:return
                    engine_config=await response.json()
                if not engine_config.get('rtsp') or engine_config.get('rtspAddress')!=video_engine.rtsp(config) or engine_config.get('rtspTransports')!=['tcp']:
                    async with app['backend'].request('PATCH',video_engine.http(config,'api_port')+'/v3/config/global/patch',json={'rtsp':True,'rtspAddress':video_engine.rtsp(config),'rtspTransports':['tcp']}) as response:
                        await response.read()
                        if response.status!=200:return
            # Controlla i percorsi realmente presenti anche dopo un riavvio del motore.
            async with app['backend'].get(video_engine.http(config,'api_port')+'/v3/config/paths/list?itemsPerPage=1000') as response:
                if response.status!=200: return
                existing={p['name'] for p in (await response.json()).get('items',[]) if p['name'].startswith((ip_cameras.PREFIX,camera_feeds.SOURCE_PREFIX))}
            specs=camera_feeds.path_specs(config,desired)
            for name in existing-set(specs):
                async with app['backend'].delete(video_engine.http(config,'api_port')+'/v3/config/paths/delete/'+name) as response:
                    await response.read()
                    if response.status==200: applied.pop(name,None)
            for name,(body,public_name) in specs.items():
                channel=desired[public_name]
                revision=hashlib.sha256((ip_cameras.source_url(channel)+channel['row']['mode']+camera_feeds.shared_url(config,public_name)).encode()).hexdigest()
                if name in existing and applied.get(name)==body and app['camera_revisions'].get(name)==revision: continue
                app['camera_feeds'].stop(name)
                action='replace' if name in existing else 'add'
                async with app['backend'].post(video_engine.http(config,'api_port')+'/v3/config/paths/'+action+'/'+name,json=body) as response:
                    await response.read()
                    if response.status==200:
                        applied[name]=body;app['camera_revisions'][name]=revision
            for name in set(applied)-set(specs): applied.pop(name,None)
            await app['camera_feeds'].reap(app['backend'],desired)

    async def camera_sync():
        while True:
            try: await sync_once()
            except (aiohttp.ClientError,asyncio.TimeoutError,web.HTTPException,OSError): pass
            await asyncio.sleep(5)

    async def camera_config(request):
        admin(request,request.method!='GET')
        if request.method=='GET':
            return web.json_response({'items':[ip_cameras.public(k,v) for k,v in camera_rows(strict=True).items()]})
        async with app['camera_lock']:
            rows=camera_rows(strict=True)
            try: body=await request.json()
            except (ValueError,TypeError): raise web.HTTPBadRequest(text='Dati non validi') from None
            if not isinstance(body,dict): raise web.HTTPBadRequest(text='Dati non validi')
            key=body.get('id') or __import__('uuid').uuid4().hex[:12]
            if not isinstance(key,str) or not ip_cameras.ID_RE.fullmatch(key): raise web.HTTPBadRequest(text='Identificativo non valido')
            if request.method=='DELETE':
                rows.pop(key,None)
            else:
                old=rows.get(key,{})
                value={**old,**{k:v for k,v in body.items() if k in ip_cameras.FIELDS and k not in ip_cameras.INI_ONLY}}
                if not body.get('password') and not body.get('clear_password'): value['password']=old.get('password','')
                if body.get('clear_password'): value['password']=''
                try: row=ip_cameras.normalize(value,config.get('lan_network','127.0.0.0/8'),config.get('ip',''))
                except ValueError as exc: raise web.HTTPBadRequest(text=str(exc)) from None
                if request.path.endswith('/test'):
                    return web.json_response(await ip_cameras.probe(row))
                rows[key]=row
                if sum(len(r['paths'].split(',')) for r in rows.values())>64: raise web.HTTPBadRequest(text='Limite di 64 canali IP raggiunto.')
            try: ip_cameras.save(base/'ip_cameras.ini',rows,protect_private_key)
            except OSError: raise web.HTTPServiceUnavailable(text='Impossibile salvare INI sul server.') from None
        return web.json_response({'ok':True,'id':key})

    shared_accounts=shared_account.Controller()
    async def shared_account_route(request):
        # Come "Prova collegamento": solo dal browser sul server, Origin verificata.
        admin(request,True)
        if request.content_length is not None and request.content_length>20000:raise web.HTTPBadRequest(text='Dati non validi')
        try: body=await request.json()
        except (ValueError,TypeError): raise web.HTTPBadRequest(text='Dati non validi') from None
        rows=camera_rows(strict=True);network=config.get('lan_network','127.0.0.0/8');server_ip=config.get('ip','')
        try:
            updates,report=await shared_accounts.run(body,rows,server=server_ip,limiter=app['camera_autoconfig'],tcp_open=camera_autoconfig.tcp_open)
        except shared_account.Busy as exc: raise web.HTTPTooManyRequests(text=str(exc)) from None
        except shared_account.SharedAccountError as exc: raise web.HTTPBadRequest(text=str(exc)) from None
        try:
            admin(request,True)
            if updates:
                async with app['camera_lock']:
                    fresh=camera_rows(strict=True)
                    if shared_account.apply(fresh,updates,rows,network,server_ip):
                        try: ip_cameras.save(base/'ip_cameras.ini',fresh,protect_private_key)
                        except OSError: raise web.HTTPServiceUnavailable(text='Impossibile salvare INI sul server.') from None
        finally:
            for update in updates.values(): update['password']=''
        return web.json_response(report)

    async def list_paths():
        async with app['backend'].get(video_engine.http(config,'api_port')+'/v3/paths/list?itemsPerPage=1000') as response:
            if response.status!=200: raise web.HTTPServiceUnavailable(text='Motore video non disponibile')
            data=await response.json()
            return [p for p in data.get('items',[]) if p.get('ready') and valid_stream(p.get('name',''))]

    async def status(request):
        refresh_settings()
        paths=await list_paths()
        return web.json_response({'service':'LOCALCAMHUB_V1','ready':True,'cameras':sum(not p['name'].startswith(ip_cameras.PREFIX) for p in paths),'max_cameras':20,
                                 'audio_default':False,'settings':{k:config[k] for k in ('width','height','fps','bitrate')}})

    async def streams(request):
        access.require(request)
        refresh_settings()
        paths=await list_paths()
        items=[{'name':p['name'],'label':p['name'][4:],'kind':'meet','ready':True,'connectable':True,
                'audio_allowed':p['name'] in app['audio_allowed'],'audio_enabled':p['name'] in app['active_audio']}
               for p in paths if not p['name'].startswith(ip_cameras.PREFIX)][:20]
        ready={p['name'] for p in paths}
        for name,channel in ip_cameras.channels(camera_rows()).items():
            row=channel['row'];available=ip_cameras.connectable(channel)
            items.append({'name':name,'label':channel['label'],'kind':'ip','camera_id':name[len(ip_cameras.PREFIX):].rsplit('-',1)[0],'provider':row.get('provider','hikvision'),'capabilities':ip_cameras.capabilities(row),'lenses':len(row['paths'].split(',')),'ready':name in ready,
                          'connectable':available and name in app['camera_applied'] and (row['mode']=='direct' or app['camera_feeds'].binary.is_file()),
                          'status':('Motore compatibilità da installare' if available and row['mode']=='compatible' and not app['camera_feeds'].binary.is_file() else 'Collegamento al motore…' if available else 'Disabilitata' if not row['enabled'] else
                                    'Indirizzo da inserire' if not row['host'] else 'Password da inserire'),
                          'audio_allowed':False,'audio_enabled':False})
        labels={d['stream']:d['name'] for d in access.registry.data['devices'].values()}
        items=[item for item in items if access.allowed(request,access.resource(item['name']))]
        for item in items:
            item['permissions']={right:access.allowed(request,access.resource(item['name']),right) for right in ('view','recordings','ptz','configure','plates')}
            if item['kind']=='meet':item['label']=labels.get(item['name'],item['label'])
        return web.json_response({'can_manage_access':access.can_manage(request),'items':items,'settings':{k:config[k] for k in ('width','height','fps','bitrate')},
            'can_control_audio':request.remote in ('127.0.0.1',config.get('ip')),
            'camera_config_error':app['camera_config_error'],
            'can_configure_cameras':request.remote in ('127.0.0.1',config.get('ip'))})

    async def audio_control(request):
        refresh_settings()
        name=request.match_info['name']
        if not valid_stream(name): raise web.HTTPBadRequest(text='Telecamera non valida')
        if name.startswith(ip_cameras.PREFIX): raise web.HTTPForbidden(text='Le telecamere IP sono solo video.')
        if request.method=='GET':
            if not access.is_admin(request):
                device,_=access.registry.subject(access.session(request))
                if not device or device['stream']!=name:access.require(request,access.resource(name))
                else:access.require(request)
        if request.method=='POST':
            if request.remote not in ('127.0.0.1',config.get('ip')):
                raise web.HTTPForbidden(text='Il consenso audio si modifica dalla pagina sul server')
            if request.headers.get('Origin')!='https://'+request.host:
                raise web.HTTPForbidden(text='Origine non autorizzata')
            value=(await request.json()).get('allowed')
            if not isinstance(value,bool): raise web.HTTPBadRequest(text='Consenso non valido')
            if value: app['audio_allowed'].add(name)
            else:
                app['audio_allowed'].discard(name)
                app['active_audio'].discard(name)
                resource=app['publish_sessions'].pop(name,None)
                if resource:
                    async with app['backend'].delete(video_engine.http(config,'webrtc_port')+resource) as response:
                        await response.read()
        video_settings={key:config[key] for key in ('width','height','fps','bitrate')}
        if request.method=='GET' and not request.headers.get('X-LCH-UI-Version'):
            # Ponte per i client gia' aperti: il vecchio watchConsent usa !==.
            # Stesso valore numerico, tipo diverso => un solo reload sulla nuova pagina.
            # Nessuna modifica alla configurazione o ai consensi.
            video_settings['bitrate']=str(video_settings['bitrate'])
        return web.json_response({'allowed':name in app['audio_allowed'],
                                  'enabled':name in app['active_audio'],
                                  'settings':video_settings})

    async def health(request): return web.Response(text='LOCALCAMHUB_V1\n')
    async def ui_release(request):
        if not all(assets.values()): raise web.HTTPServiceUnavailable(text='Interfaccia non completa')
        return web.json_response({'version':ui_version})
    def asset(name,content_type):
        async def send(request):
            if not assets[name]: raise web.HTTPServiceUnavailable(text='Interfaccia non completa')
            return web.Response(body=assets[name],content_type=content_type,
                                headers={'X-LCH-UI-Version':ui_version})
        return send
    page=asset('video.html','text/html')
    rtc_script=asset('video.js','application/javascript')
    cameras_script=asset('cameras.js','application/javascript')
    qr_script=asset('jsqr.js','application/javascript')
    updates_script=asset('updates.js','application/javascript')
    events_script=asset('events.js','application/javascript')
    controls_script=asset('controls.js','application/javascript')
    controls_style=asset('controls.css','text/css')
    logo=asset('logo.png','image/png')

    async def relay(request):
        name=request.match_info['name'];mode=request.match_info['mode'];session=request.match_info.get('session','')
        if not valid_stream(name) or mode not in ('whip','whep') or (session and not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}',session)):
            raise web.HTTPBadRequest(text='Percorso stream non valido')
        resource_path='/'+name+'/'+mode+('/'+session if session else '')
        if request.method=='DELETE':
            if not access.owns(request,resource_path):raise web.HTTPForbidden(text='Sessione video di un altro collegamento.')
        elif mode=='whip':access.can_publish(request,name)
        else:access.require(request,access.resource(name))
        if name.startswith(ip_cameras.PREFIX):
            if mode!='whep': raise web.HTTPForbidden(text='Sorgente IP riservata al server.')
            channels=ip_cameras.channels(camera_rows())
            channel=channels.get(name)
            if name not in app['camera_applied'] or not channel or not ip_cameras.connectable(channel): raise web.HTTPServiceUnavailable(text='Telecamera IP non configurata.')
        origin=request.headers.get('Origin')
        if origin and origin!='https://'+request.host:
            raise web.HTTPForbidden(text='Origine non autorizzata')
        if request.method=='POST' and session:
            raise web.HTTPMethodNotAllowed(request.method,['DELETE'])
        body=await request.read()
        if request.method=='POST':
            if request.content_type!='application/sdp' or b'm=video ' not in body:
                raise web.HTTPBadRequest(text='Richiesto flusso video')
            if reject_audio_sdp(body) and name not in app['audio_allowed']:
                raise web.HTTPForbidden(text='Audio non consentito dal server')
        if name.startswith(ip_cameras.PREFIX) and request.method=='POST' and channel['row']['mode']=='compatible':
            try: await app['camera_feeds'].ensure(name,channel,app['backend'])
            except RuntimeError as exc: raise web.HTTPServiceUnavailable(text=str(exc)) from None
        path='/'+name+'/'+mode+('/'+session if session else '')
        headers={key:request.headers[key] for key in ('Content-Type','If-Match') if key in request.headers}
        async def forward():
            async with app['backend'].request(request.method,video_engine.http(config,'webrtc_port')+path,data=body,headers=headers,allow_redirects=False) as response:
                data=await response.read()
                if request.method=='POST' and response.status==201 and reject_audio_sdp(data) and name not in app['audio_allowed']:
                    raise web.HTTPBadGateway(text='Risposta audio del motore rifiutata')
                if name.startswith(ip_cameras.PREFIX) and response.status>=400:
                    return web.Response(status=response.status,text='Video IP non disponibile o codec non compatibile.')
                returned={k:v for k,v in response.headers.items() if k.lower() in ('content-type','etag','accept-patch')}
                location=response.headers.get('Location')
                if location:
                    locpath=urlsplit(location).path
                    if not locpath.startswith('/'+name+'/'+mode+'/'):
                        raise web.HTTPBadGateway(text='Sessione motore non riconosciuta')
                    returned['Location']='/rtc'+locpath
                    if request.method=='POST' and response.status==201:
                        access.track(request,locpath,name,mode,returned)
                        if not access.valid(access.resources[locpath]):
                            await access.reconcile()
                            raise web.HTTPForbidden(text='Permesso revocato durante il collegamento.')
                if request.method=='DELETE' and response.status in (200,204,404):access.resources.pop(path,None)
                return web.Response(status=response.status,body=data,headers=returned)
        if request.method=='POST' and mode=='whip':
            async with app['publish_lock']:
                paths=await list_paths()
                now=time.monotonic()
                pending=app['pending_publish']
                for key in list(pending):
                    if pending[key]<now: del pending[key]
                occupied={p['name'] for p in paths if not p['name'].startswith(ip_cameras.PREFIX)}|set(pending)
                if len(occupied)>=20 and name not in occupied:
                    raise web.HTTPTooManyRequests(text='Limite 20 telecamere raggiunto')
                response=await forward()
                if response.status==201:
                    pending[name]=now+30
                    app['publish_sessions'][name]=urlsplit(response.headers['Location'][4:]).path
                    if reject_audio_sdp(body): app['active_audio'].add(name)
                    else: app['active_audio'].discard(name)
                return response
        if request.method=='DELETE' and mode=='whip':
            app['pending_publish'].pop(name,None)
            app['active_audio'].discard(name)
            app['publish_sessions'].pop(name,None)
        return await forward()

    app.router.add_get('/',page);app.router.add_get('/video.html',page)
    app.router.add_get('/video.js',rtc_script);app.router.add_get('/health.txt',health)
    app.router.add_get('/logo.png',logo)
    app.router.add_get('/cameras.js',cameras_script)
    app.router.add_get('/jsqr.js',qr_script)
    app.router.add_get('/updates.js',updates_script)
    app.router.add_get('/events.js',events_script)
    app.router.add_get('/controls.js',controls_script)
    app.router.add_get('/controls.css',controls_style)
    app.router.add_get('/branding.js',asset('branding.js','application/javascript'))
    app.router.add_get('/access.js',asset('access.js','application/javascript'))
    app.router.add_get('/access.css',asset('access.css','text/css'))
    app.router.add_get('/integrations.js',asset('integrations.js','application/javascript'))
    # PWA e notifiche push: service worker con ambito '/' e manifest installabile.
    app.router.add_get('/push.js',asset('push.js','application/javascript'))
    app.router.add_get('/sw.js',asset('sw.js','application/javascript'))
    app.router.add_get('/manifest.webmanifest',asset('manifest.webmanifest','application/manifest+json'))
    app.router.add_get('/icon-192.png',asset('icon-192.png','image/png'))
    app.router.add_get('/icon-512.png',asset('icon-512.png','image/png'))
    app.router.add_get('/api/ui-version',ui_release)
    async def restart_engine(request):
        admin(request,True)
        app['engine_restart'].set()
        return web.json_response({'message':'Riavvio del motore richiesto. I video si riconnettono automaticamente.'},status=202)
    app.router.add_post('/api/video-engine/restart',restart_engine)
    app.router.add_get('/api/ip-cameras',camera_config)
    app.router.add_post('/api/ip-cameras',camera_config)
    app.router.add_delete('/api/ip-cameras',camera_config)
    app.router.add_post('/api/ip-cameras/test',camera_config)
    app.router.add_post('/api/ip-cameras/shared-account',shared_account_route)
    app.router.add_get('/api/status',status);app.router.add_get('/api/streams',streams)
    app.router.add_get('/api/audio/{name}',audio_control)
    app.router.add_post('/api/audio/{name}',audio_control)
    app.router.add_route('POST','/rtc/{name}/{mode}',relay)
    app.router.add_route('DELETE','/rtc/{name}/{mode}/{session}',relay)
    recording_routes.install(app,base,camera_rows,admin,access)
    app['recording_archive'].stream_source=lambda name,channel:camera_feeds.shared_url(config,name)
    camera_routes.install(app,camera_rows,admin,access)
    video_engine.install_network(app,base,config,admin,'server.json')
    from localcamhub_app.client import client_updates
    client_updates.install(app,base,config,admin,protect_private_key)
    from localcamhub_app.plates import plate_recognition
    plate_recognition.install(app,base,camera_rows,admin,access,protect_private_key)
    # API v1: token bearer propri, separati da cookie e Origin delle rotte esistenti.
    from localcamhub_app.server import api_v1
    api_v1.install(app,base,config,camera_rows,access,protect_private_key)
    # Le notifiche ascoltano app['event_bus'] (bus dell'API v1) se presente all'avvio.
    from localcamhub_app.server import push_notifications
    push_notifications.install(app,base,access,protect_private_key,camera_rows)
    # CA locale per i telefoni: solo certificato pubblico e indirizzo della porta dedicata.
    from localcamhub_app.server import phone_ca
    phone_ca.install(app,base,config)
    return app
