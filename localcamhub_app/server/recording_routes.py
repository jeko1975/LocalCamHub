# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""API LAN per eventi microSD e configurazione archivio sul server."""
import asyncio
from datetime import datetime,timedelta
import hashlib
from pathlib import Path
import re
import secrets
import shutil
import time
import threading
from aiohttp import web
from localcamhub_app.server import camera_archive
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.cameras import stream_recordings
from localcamhub_app.cameras import sd_recordings as sd

def install(app,base,rows,admin,access=None):
    archive=camera_archive.Archive(base,rows)
    recorder=stream_recordings.Recorder(archive);app['recording_archive']=archive;app['recording_recorder']=recorder
    jobs={};queries={};catalog={};tasks=set()
    local_previews=asyncio.Semaphore(1)
    cache_writer=threading.Lock()
    def cache_operation(operation):
        def write():
            with cache_writer:return operation()
        return write
    cache=Path(base)/'event-cache'
    if cache.exists():
        for partial in cache.glob('*.part'):
            if re.fullmatch(r'[a-f0-9]{32}(?:\.sdk)?\.part',partial.name):partial.unlink(missing_ok=True)
    def launch(job,operation,*,local=False):
        async def run():
            job['state']='queued'
            try:
                def perform():
                    if archive.stop.is_set():raise sd.RecordingError('Server in riavvio.')
                    if access:access.require_owner(job['_request'],job['_owner'],'ip:'+job['_camera'],'recordings')
                    if access and job.get('_plates'):access.require(job['_request'],'ip:'+job['_camera'],'plates')
                    job['state']='running'
                    return operation()
                def serial():
                    with archive.transfer:return perform()
                if local:
                    # Local transcoding never acquires the camera transfer lock.
                    # One CPU task at a time, held until its thread really exits.
                    async with local_previews:
                        work=asyncio.create_task(asyncio.to_thread(perform))
                        try:result=await asyncio.shield(work)
                        except asyncio.CancelledError:
                            while not work.done():
                                try:await asyncio.shield(work)
                                except asyncio.CancelledError:continue
                                except Exception:break
                            await asyncio.gather(work,return_exceptions=True)
                            raise
                else:result=await asyncio.to_thread(serial)
                job['result']=result;job['state']='ready'
            except sd.RecordingError as exc:
                job['state']='error';job['message']=str(exc)
            except Exception:
                job['state']='error';job['message']='Anteprima locale non riuscita: verificare video e spazio temporaneo.' if local else 'Operazione SD non riuscita: verificare memoria, collegamento o compatibilità del modello.'
        task=asyncio.create_task(run());tasks.add(task);task.add_done_callback(tasks.discard)
    def new_job(request,camera,plates=False):
        now=time.monotonic()
        for key,value in list(jobs.items()):
            if value['state'] not in ('queued','running') and now-value['created']>1800:
                path=value.get('path')
                if path and not value.get('_archived'):
                    try:path.unlink(missing_ok=True)
                    except OSError:pass
                jobs.pop(key,None)
        if sum(j['state'] in ('queued','running') for j in jobs.values())>=8:raise web.HTTPTooManyRequests(text='Coda SD occupata: riprovare tra poco.')
        ident=secrets.token_hex(16);job={'id':ident,'created':now,'state':'queued','_request':request,'_owner':access.owner(request) if access else '', '_camera':camera,'_plates':plates};jobs[ident]=job
        return job
    def public(job):
        result={k:job[k] for k in ('id','state','message','result') if k in job}
        return result
    def register_archived(camera,event,plates=False):
        ident=hashlib.sha256(('plates:'+event['id']).encode()).hexdigest() if plates else event['id']
        catalog[ident]=(camera,{**event,'_inventory_id':event['id'],'_plate_access':plates},time.monotonic())
        return {'id':ident,'start':event['start'],'end':event['end']}
    app['register_archived_event']=register_archived
    def get_row(camera):
        row=rows().get(camera)
        if not row or not row['enabled'] or not row['host'] or not row['password']:raise web.HTTPNotFound(text='Telecamera SD non configurata.')
        return row
    def origin(request):
        if request.headers.get('Origin') and request.headers['Origin']!='https://'+request.host:raise web.HTTPForbidden(text='Origine non autorizzata')
    async def search(request):
        origin(request);camera=request.match_info['camera']
        if access:access.require(request,'ip:'+camera,'recordings')
        plate_mode=request.query.get('plate')=='1'
        if access and plate_mode:access.require(request,'ip:'+camera,'plates')
        for ident,(_,_,created) in list(catalog.items()):
            if time.monotonic()-created>3600:catalog.pop(ident,None)
        try:
            start=sd.instant(request.query['start']);end=sd.instant(request.query['end'])
            if not timedelta(0)<end-start<=timedelta(hours=26):raise ValueError()
        except (KeyError,ValueError):raise web.HTTPBadRequest(text='Scegliere un solo giorno di ricerca.') from None
        if request.query.get('source')=='server':
            result=[]
            with archive.database() as db:
                records=db.execute("SELECT f.id,f.start,f.end,f.path,f.size,l.lens,l.format FROM files f LEFT JOIN live_files l ON f.id=l.id WHERE f.camera=? AND f.removed=0 AND (f.path LIKE '%.mp4' OR f.path LIKE '%.mkv') AND f.start<? AND f.end>? ORDER BY f.start LIMIT 5000",(camera,sd.stamp(end),sd.stamp(start))).fetchall()
            for ident,begin,finish,relative,size,lens,format in records:
                event={'id':ident,'start':begin,'end':finish,'lens':lens or '', 'format':format or 'mp4','size':size,'source':'Diretta' if format else 'Copia SD'}
                catalog[ident]=(camera,{**event,'_archive':relative,'_directory':archive.config['directory']},time.monotonic());result.append(event)
            return web.json_response({'state':'ready','result':{'items':result}})
        row=get_row(camera);end=min(end,datetime.now(sd.UTC)-timedelta(minutes=2))
        key=(access.owner(request) if access else '',camera,sd.stamp(start),sd.stamp(end),plate_mode)
        # Il limite finale del giorno corrente cambia: riusa per 60 secondi la stessa ricerca.
        for old,ident in list(queries.items()):
            if ident not in jobs:queries.pop(old,None)
            elif old[0:3]==key[0:3] and old[4]==key[4] and time.monotonic()-jobs[ident]['created']<60:return web.json_response(public(jobs[ident]))
        job=new_job(request,camera,plate_mode);queries[key]=job['id']
        def operation():
            events=sd.Device(row).discover().list_events(start,end) if start<end else []
            result=[]
            for event in events:
                ident=secrets.token_hex(32) if plate_mode else hashlib.sha256((camera+event['id']).encode()).hexdigest();catalog[ident]=(camera,{**event,'_plate_access':plate_mode},time.monotonic())
                result.append({'id':ident,'start':event['start'],'end':event['end'],'lens':event['token'].rsplit('_',1)[-1] if event['token'].rsplit('_',1)[-1].isdigit() else ''})
            for ident,(_,_,created) in list(catalog.items()):
                if time.monotonic()-created>3600:catalog.pop(ident,None)
            return {'items':result,'label':row['label']}
        launch(job,operation);return web.json_response(public(job),status=202)
    async def job_status(request):
        job=jobs.get(request.match_info['job'])
        if not job:raise web.HTTPNotFound(text='Operazione scaduta: ripetere la ricerca.')
        if access:access.require_owner(request,job['_owner'],'ip:'+job['_camera'],'recordings')
        if access and job.get('_plates'):access.require(request,'ip:'+job['_camera'],'plates')
        return web.json_response(public(job))
    async def media(request):
        origin(request)
        if request.headers.get('Origin')!='https://'+request.host:raise web.HTTPForbidden(text='Origine non autorizzata')
        try:
            body=await request.json()
            if not isinstance(body,dict):raise ValueError()
            ident=body['id'];compatible=body.get('preview',False)
            if not isinstance(ident,str) or len(ident)>128 or not isinstance(compatible,bool):raise ValueError()
        except (ValueError,KeyError,TypeError):raise web.HTTPBadRequest(text='Evento non valido') from None
        found=catalog.get(ident)
        if not found:raise web.HTTPNotFound(text='Evento scaduto: ripetere la ricerca.')
        camera,event,_=found
        if access:access.require(request,'ip:'+camera,'recordings')
        if access and event.get('_plate_access'):access.require(request,'ip:'+camera,'plates')
        cache.mkdir(exist_ok=True)
        for job in jobs.values():
            if (not access or job['_owner']==access.owner(request)) and job.get('event')==(ident,compatible) and (job['state'] in ('queued','running') or job['state']=='ready' and job.get('path') and job['path'].is_file()):return web.json_response(public(job))
        # Il piccolo cache manuale non cresce oltre 512 MiB; l'archivio ha un limite separato.
        for file in sorted(cache.glob('*.mp4'),key=lambda p:p.stat().st_mtime):
            if sum(p.stat().st_size for p in cache.glob('*.mp4'))<128*1024**2:break
            if time.time()-file.stat().st_mtime>1800:file.unlink(missing_ok=True)
        if sum(p.stat().st_size for p in cache.glob('*') if p.is_file())>256*1024**2:raise web.HTTPTooManyRequests(text='Cache eventi occupata: attendere prima di un nuovo video.')
        if '_archive' in event:
            if event['_directory']!=archive.config['directory']:raise web.HTTPNotFound(text='Archivio cambiato: ripetere la ricerca.')
            root=Path(archive.config['directory']);source=archive.owned_path(root,event['_archive'])
            with archive.database() as db:present=db.execute('SELECT 1 FROM files WHERE id=? AND removed=0 AND path=?',(event.get('_inventory_id',ident),event['_archive'])).fetchone()
            if not present or not source.is_file():raise web.HTTPNotFound(text='Video eliminato dalla rotazione: ripetere la ricerca.')
            job=new_job(request,camera,bool(event.get('_plate_access')));job['event']=(ident,compatible)
            if not compatible:
                job.update(state='ready',path=source,_archived=True,result={'url':'/api/ip-event-files/'+job['id']+source.suffix,'format':source.suffix[1:]})
            else:
                job['path']=cache/(job['id']+'.mp4')
                def operation():
                    temp=job['path'].with_suffix('.part');lease=None
                    try:
                        with archive.config_lock,archive.storage_lock:
                            if event['_directory']!=archive.config['directory']:raise sd.RecordingError('Archivio cambiato: ripetere la ricerca.')
                            source=archive.owned_path(Path(archive.config['directory']),event['_archive'])
                            file_id=event.get('_inventory_id',ident)
                            with archive.database() as db:present=db.execute('SELECT 1 FROM files WHERE id=? AND camera=? AND removed=0 AND path=?',(file_id,camera,event['_archive'])).fetchone()
                            if not present or not source.is_file():raise sd.RecordingError('Video eliminato dalla rotazione: ripetere la ricerca.')
                            lease=archive.acquire_read_lease(file_id)
                        existing=sum(p.stat().st_size for p in cache.glob('*') if p.is_file())
                        budget=min(256*1024**2,512*1024**2-existing,shutil.disk_usage(cache).free-64*1024**2)
                        if budget<1024:raise sd.RecordingError('Cache temporanea occupata.')
                        asyncio.run(stream_recordings.preview(Path(base)/'ffmpeg.exe',source,temp,budget,archive.stop))
                        temp.replace(job['path'])
                    finally:
                        try:temp.unlink(missing_ok=True)
                        finally:
                            if lease is not None:archive.release_read_lease(lease)
                    return {'url':'/api/ip-event-files/'+job['id']+'.mp4','format':'mp4'}
                launch(job,cache_operation(operation),local=True)
            return web.json_response(public(job),status=202)
        row=get_row(camera)
        job=new_job(request,camera,bool(event.get('_plate_access')));job['event']=(ident,compatible);job['path']=cache/(job['id']+'.mp4')
        def operation():
            temp=job['path'].with_suffix('.part')
            existing=sum(p.stat().st_size for p in cache.glob('*') if p.is_file())
            budget=min(256*1024**2,512*1024**2-existing,shutil.disk_usage(cache).free-64*1024**2)
            if budget<1024:raise sd.RecordingError('Cache temporanea occupata.')
            sd.download(row,event,temp,Path(base)/'ffmpeg.exe',budget,archive.stop,compatible=compatible)
            temp.replace(job['path'])
            return {'url':'/api/ip-event-files/'+job['id']+'.mp4'}
        launch(job,cache_operation(operation));return web.json_response(public(job),status=202)
    async def file(request):
        job=jobs.get(request.match_info['job'])
        if not job or job['state']!='ready' or 'path' not in job or not job['path'].is_file():raise web.HTTPNotFound(text='Video scaduto: ripetere lo scaricamento.')
        if access:access.require_owner(request,job['_owner'],'ip:'+job['_camera'],'recordings')
        if access and job.get('_plates'):access.require(request,'ip:'+job['_camera'],'plates')
        headers={}
        if request.query.get('download')=='1':headers['Content-Disposition']='attachment; filename="evento-'+job['id'][:12]+job['path'].suffix+'"'
        return web.FileResponse(job['path'],headers=headers)
    async def config(request):
        admin(request,request.method!='GET')
        if request.method=='POST':
            try:body=await request.json();await asyncio.to_thread(archive.save,body)
            except (ValueError,OSError):raise web.HTTPBadRequest(text='Impostazioni non salvate: verificare cartella dedicata, giorni, orari e spazio.') from None
        channels=ip_cameras.channels(rows())
        return web.json_response({**archive.config_status(),'live':recorder.public(),'cameras':[{'name':name,'label':ch['label']} for name,ch in channels.items()],'sd_cameras':[{'key':key,'label':row['label'],'sd_events':True} for key,row in rows().items() if row.get('provider','hikvision')=='hikvision']})
    async def context(app):
        worker=asyncio.create_task(archive.run())
        live_worker=asyncio.create_task(recorder.run())
        try:yield
        finally:
            archive.close();worker.cancel();live_worker.cancel()
            for task in list(tasks):task.cancel()
            await asyncio.gather(worker,live_worker,*list(tasks),return_exceptions=True)
    app.cleanup_ctx.append(context)
    app.router.add_get('/api/ip-events/{camera}',search)
    app.router.add_get('/api/ip-event-jobs/{job}',job_status)
    app.router.add_post('/api/ip-event-media',media)
    app.router.add_get('/api/ip-event-files/{job}.mp4',file)
    app.router.add_get('/api/ip-event-files/{job}.mkv',file)
    app.router.add_get('/api/archive',config);app.router.add_post('/api/archive',config)
    return archive
