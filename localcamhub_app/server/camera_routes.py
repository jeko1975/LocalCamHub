# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""API comandi e impostazioni interne: movimento e impostazioni autorizzati per utente e PC."""
import asyncio
import secrets
import threading
import time
from aiohttp import web
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import camera_discovery
from localcamhub_app.cameras import camera_autoconfig

def install(app,rows,admin,access=None):
    jobs={};busy=set();tasks=set();contexts={};stop=threading.Event();slots=asyncio.Semaphore(2)
    def origin(request,write=False):
        value=request.headers.get('Origin')
        if (write or value) and value!='https://'+request.host:raise web.HTTPForbidden(text='Origine non autorizzata.')
    def row_for(camera):
        row=rows().get(camera)
        if not row or not row['enabled'] or not row['host'] or not row['password']:raise web.HTTPNotFound(text='Telecamera non disponibile.')
        return row
    async def command(request):
        origin(request,True)
        camera=request.match_info['camera']
        if access:access.require(request,'ip:'+camera)
        row=row_for(camera)
        try:
            if request.content_length and request.content_length>60000:raise ValueError()
            body=await request.json()
            if not isinstance(body,dict) or body.get('action') not in ('read','save','ptz_info','ptz','stop','preset'):raise ValueError()
            if type(body.get('lens')) is not int or not 1<=body['lens']<=4:raise ValueError()
            # Conferma esplicita di "Salva comunque" (osd/motion): solo booleana e solo su save; non cambia diritti ne' via.
            if 'confirm_relrec_loss' in body and (body['action']!='save' or type(body['confirm_relrec_loss']) is not bool):raise ValueError()
            if not access and (body['action']=='save' or body['action']=='preset' and body.get('command') in ('set','remove')):admin(request,True)
            if body['action']=='preset':
                if body.get('command') not in ('goto','home','set','remove') or not isinstance(body.get('id',''),str) or len(body.get('id',''))>128 or not isinstance(body.get('name',''),str) or not 1<=len(body.get('name',' '))<=64:raise ValueError()
        except (ValueError,TypeError):raise web.HTTPBadRequest(text='Comando non valido.') from None
        if body['action'] in ('read','save') and row.get('provider','hikvision')!='hikvision':
            raise web.HTTPNotImplemented(text='Impostazioni interne SDK non disponibili per questo tipo di telecamera. Usare la sua app; visione RTSP e controlli ONVIF restano separati.')
        rights=['configure'] if body['action'] in ('read','save') else ['ptz']
        if body['action']=='preset' and body.get('command') in ('set','remove'):rights.append('configure')
        if access:
            for right in rights:access.require(request,'ip:'+camera,right)
        body={k:v for k,v in body.items() if k in ('action','lens','direction','speed','duration','command','id','name','group','revision','changes','confirm_relrec_loss')}
        identity=tuple(row.get(k) for k in ('host','username','password','onvif_port','provider'))
        context=contexts.get(camera)
        if body['action'] in ('ptz','stop','preset') and context and context[0]==identity and time.monotonic()-context[1]<300:body['_onvif']=context[2]
        now=time.monotonic()
        for key,job in list(jobs.items()):
            if job['state'] not in ('queued','running') and now-job['_created']>300:jobs.pop(key,None)
        if len(tasks)>=8 or camera in busy and body['action']!='stop':raise web.HTTPTooManyRequests(text='Telecamera occupata: attendere il completamento del comando.')
        ident=secrets.token_hex(16);job={'id':ident,'state':'queued','_created':now,'_owner':access.owner(request) if access else '', '_camera':camera,'_rights':rights};jobs[ident]=job
        if body['action']!='stop':busy.add(camera)
        async def run():
            try:
                async with slots:
                    if access:
                        for right in rights:access.require_owner(request,job['_owner'],'ip:'+camera,right)
                    job['state']='running'
                    worker=sd.retry_worker if body['action'] in ('read','ptz_info') else sd._worker
                    result=await asyncio.to_thread(worker,'control',row,stop=stop,request=body)
                    private=result.pop('_onvif',None)
                    if private:contexts[camera]=(identity,time.monotonic(),private)
                    if body['action']=='preset':contexts.pop(camera,None)
                    job.update(state='ready',result=result)
            except sd.RecordingError as exc:job.update(state='error',message=str(exc))
            except Exception:job.update(state='error',message='Controllo non riuscito: rileggere le impostazioni prima di riprovare.')
            finally:
                if body['action']!='stop':busy.discard(camera)
        task=asyncio.create_task(run());tasks.add(task);task.add_done_callback(tasks.discard)
        return web.json_response({'id':ident,'state':job['state']},status=202)
    async def status(request):
        origin(request);job=jobs.get(request.match_info['job'])
        if not job:raise web.HTTPNotFound(text='Operazione scaduta.')
        if access:
            for right in job['_rights']:access.require_owner(request,job['_owner'],'ip:'+job['_camera'],right)
        return web.json_response({k:v for k,v in job.items() if not k.startswith('_')})
    discovery=camera_discovery.Controller()
    def discovery_admin(request):
        origin(request,True)
        if access:
            access.require(request)
            if not access.can_manage(request):raise web.HTTPForbidden(text='Accedi come amministratore per cercare telecamere nella rete.')
        else:admin(request,True)
    async def discovery_body(request):
        if request.content_length and request.content_length>4096:raise web.HTTPBadRequest(text='Richiesta troppo grande.')
        try:
            raw=await request.read()
            if len(raw)>4096:raise ValueError()
            import json
            body=json.loads(raw)
            if not isinstance(body,dict):raise ValueError()
            return body
        except (ValueError,TypeError,RecursionError):raise web.HTTPBadRequest(text='Richiesta non valida.') from None
    async def discover(request):
        discovery_admin(request);body=await discovery_body(request)
        if set(body)-{'action','tcp_scan'} or body.get('action','start') not in ('start','cancel') or type(body.get('tcp_scan',False)) is not bool:
            raise web.HTTPBadRequest(text='Opzione di ricerca non valida.')
        if body.get('action')=='cancel':return web.json_response(discovery.cancel())
        try:result=await discovery.scan(app.get('config',{}),rows(),body.get('tcp_scan',False))
        except camera_discovery.DiscoveryBusy as error:raise web.HTTPTooManyRequests(text=str(error),headers={'Retry-After':'30'}) from None
        except camera_discovery.DiscoveryError as error:raise web.HTTPBadRequest(text=str(error)) from None
        discovery_admin(request)
        return web.json_response(result)
    async def identify(request):
        discovery_admin(request);body=await discovery_body(request)
        if set(body)!={'hint'}:raise web.HTTPBadRequest(text='Dati identificativi non validi.')
        try:hint=camera_discovery.identify_hint(body['hint'],app.get('config',{}))
        except camera_discovery.DiscoveryError as error:raise web.HTTPBadRequest(text=str(error)) from None
        return web.json_response({'hint':hint,'message':'Dati identificativi da verificare. Il QR non fornisce l’account locale della telecamera.'})
    autoconfig=camera_autoconfig.Controller()
    # Same in-memory rejection register for the shared Tapo account (video_server).
    app['camera_autoconfig']=autoconfig
    async def autoconfigure(request):
        # Stessa autorizzazione di "Prova collegamento": browser sul server e Origin verificata.
        admin(request,True);body=await discovery_body(request)
        action=body.pop('action','start')
        if action=='cancel' and not body:return web.json_response(autoconfig.cancel())
        if action!='start':raise web.HTTPBadRequest(text='Richiesta di rilevamento non valida.')
        feeds=app.get('camera_feeds');binary=getattr(feeds,'binary',None)
        try:
            result=await autoconfig.run(body,app.get('config',{}),rows(),ffmpeg=binary if binary is not None and binary.is_file() else None)
        except camera_autoconfig.Busy as error:raise web.HTTPTooManyRequests(text=str(error)) from None
        except camera_autoconfig.AutoconfigError as error:
            if error.kind=='invalid':raise web.HTTPBadRequest(text=str(error)) from None
            return web.json_response({'state':'error','kind':error.kind,'message':str(error)})
        except camera_discovery.DiscoveryError as error:raise web.HTTPBadRequest(text=str(error)) from None
        admin(request,True)
        return web.json_response(result)
    app.router.add_post('/api/ip-cameras/autoconfigure',autoconfigure)
    app.router.add_post('/api/ip-cameras/discover',discover)
    app.router.add_post('/api/ip-cameras/identify',identify)
    async def lifecycle(app):
        try:yield
        finally:
            stop.set();discovery.cancel();autoconfig.cancel()
            if tasks:await asyncio.gather(*list(tasks),return_exceptions=True)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_post('/api/ip-control/{camera}',command)
    app.router.add_get('/api/ip-control-jobs/{job}',status)
