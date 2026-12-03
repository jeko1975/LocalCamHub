# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pacchetto client pubblico della LAN: nessuna password o chiave privata."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import uuid
import zipfile
from localcamhub_app.client import client_msi
from localcamhub_app.server import branding_store as branding

FILES=('avvia_vid.exe','avvia_vid.ini','video-server.crt')
MANIFEST='avvia_vid.release.json'
MAX_EXE=160*1024**2


def resolve_folder(value):
    if not isinstance(value,str) or not value.strip() or len(value)>2048:raise ValueError('Cartella aggiornamenti non valida.')
    match=re.match(r'^\{(dropbox|onedrive)\}',value,re.I)
    if match:
        kind=match[1].lower();home=None
        if kind=='onedrive':home=os.environ.get('OneDrive') or os.environ.get('OneDriveCommercial')
        else:
            for env in ('LOCALAPPDATA','APPDATA'):
                info=Path(os.environ.get(env,''))/'Dropbox'/'info.json'
                try:
                    data=json.loads(info.read_text(encoding='utf-8-sig'))
                    home=next((v['path'] for v in data.values() if isinstance(v,dict) and isinstance(v.get('path'),str)),None)
                    if home:break
                except (OSError,ValueError):pass
        if not home:raise ValueError('Cartella cloud non individuata su questo PC.')
        value=str(Path(home)/value[match.end():].lstrip('/\\'))
    path=Path(value).expanduser()
    if not path.is_absolute() or '..' in path.parts or path.is_symlink() or path.is_junction():raise ValueError('Usare una cartella assoluta senza collegamenti.')
    return path


def manifest(raw):
    if len(raw)>16384:raise ValueError('Manifest troppo grande.')
    data=json.loads(raw.decode('utf-8-sig'))
    if not isinstance(data,dict) or data.get('schema')!=1 or set(data.get('files',{}))!=set(FILES):raise ValueError('Manifest non valido.')
    if any(not isinstance(v,str) or not re.fullmatch('[0-9a-f]{64}',v) for v in data['files'].values()):raise ValueError('Impronte non valide.')
    return data


class Distribution:
    def __init__(self,base,config,protect):
        self.base=Path(base);self.config=config;self.protect=protect;self.folder=self.base/'client-package';self.path=self.base/'client_updates.json'
        self.settings={'enabled':True,'mode':'https','folder':''}
        if self.path.exists():
            self.settings.update(json.loads(self.path.read_text(encoding='utf-8-sig')))
        self.lock=asyncio.Lock()
    def save(self,body):
        if not isinstance(body,dict) or set(body)-{'enabled','mode','folder','action'}:raise ValueError('Impostazioni non valide.')
        chosen={k:body.get(k,v) for k,v in self.settings.items()}
        if type(chosen['enabled']) is not bool or chosen['mode'] not in ('https','folder') or not isinstance(chosen['folder'],str):raise ValueError('Impostazioni non valide.')
        if chosen['mode']=='folder':resolve_folder(chosen['folder'])
        temp=self.path.with_name(self.path.name+'.'+uuid.uuid4().hex+'.tmp')
        try:
            temp.touch(exist_ok=False);self.protect(temp);temp.write_text(json.dumps(chosen),encoding='utf8');temp.replace(self.path)
        finally:temp.unlink(missing_ok=True)
        self.settings=chosen
    def current(self):
        try:return manifest((self.folder/MANIFEST).read_bytes())
        except (OSError,ValueError):return None
    def msi_info(self):
        current=self.current();path=self.base/'client-package.msi'
        try:
            data=json.loads((self.base/'client-package.msi.json').read_text('utf-8'))
            if current is None or data.get('authoring_version')!=client_msi.AUTHORING_VERSION or data['release']!=current or path.stat().st_size!=data['size']:return None
            return data
        except (OSError,ValueError,KeyError,TypeError):return None
    def public(self):
        current=self.current();formats={'zip':'/api/client-package.zip'} if current else {}
        if self.msi_info():formats['msi']='/api/client-package.msi'
        return {'enabled':self.settings['enabled'],'mode':self.settings['mode'],'folder':self.settings['folder'] if self.settings['mode']=='folder' else '', 'release':current,'available':current is not None,'download':formats.get('msi','/api/client-package.zip'),'formats':formats,'preferred_format':'msi' if 'msi' in formats else 'zip'}
    def prepare(self):
        binary=self.base/'client-binary'/'avvia_vid.exe'
        if not binary.is_file() or binary.stat().st_size>MAX_EXE:raise ValueError('Installare prima il binario client verificato nella cartella client-binary del server.')
        cert=self.base/'video-server.crt'
        if not cert.is_file():cert=self.base/'server.crt'
        pem=cert.read_text(encoding='ascii');der=ssl.PEM_cert_to_DER_cert(pem)
        if 'PRIVATE KEY' in pem:raise ValueError('Certificato pubblico non valido.')
        self.folder.mkdir(exist_ok=True)
        url='https://'+self.config['ip']+':'+str(self.config.get('port',9443))
        ini='[video]\nurl = '+url+'\ncertificate = video-server.crt\ncertificate_sha256 = '+hashlib.sha256(der).hexdigest()+'\n'
        shutil.copyfile(binary,self.folder/'avvia_vid.exe');(self.folder/'avvia_vid.ini').write_text(ini,encoding='utf-8-sig');(self.folder/'video-server.crt').write_text(pem,encoding='ascii')
        hashes={name:hashlib.sha256((self.folder/name).read_bytes()).hexdigest() for name in FILES}
        data={'schema':1,'files':hashes};data['version']=hashlib.sha256(json.dumps(hashes,sort_keys=True).encode()).hexdigest()[:24]
        raw=json.dumps(data,sort_keys=True).encode();temp=self.folder/(MANIFEST+'.tmp');temp.write_bytes(raw);temp.replace(self.folder/MANIFEST)
        # Installer runs without elevation; the client validates TLS before user certificate trust.
        script="$ErrorActionPreference='Stop'\nStart-Process -FilePath (Join-Path $PSScriptRoot 'avvia_vid.exe') -WorkingDirectory $PSScriptRoot -WindowStyle Hidden\n"
        target=self.base/'client-package.zip';temp=target.with_suffix('.zip.tmp')
        try:
            with zipfile.ZipFile(temp,'w',zipfile.ZIP_DEFLATED) as archive:
                for name in (*FILES,MANIFEST):archive.write(self.folder/name,name)
                archive.writestr('Installa.cmd','@echo off\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Installa.ps1"\r\n')
                archive.writestr('Installa.ps1','\ufeff'+script)
                archive.writestr('LEGGIMI.txt','Estrarre tutti i file in una cartella locale e aprire Installa.cmd. Nessun privilegio amministratore richiesto. Il client verifica il certificato pubblico e installa la propria copia locale e avvio automatico.\nNon sono incluse password utenti o delle telecamere.\n')
            temp.replace(target)
        finally:temp.unlink(missing_ok=True)
        product=branding.Store(self.base/'branding_store.json').snapshot()['name']
        existing=self.msi_info()
        if not existing or existing.get('product_name')!=product:
            pending=self.base/('client-package.'+uuid.uuid4().hex+'.msi')
            try:
                result=client_msi.build(self.folder,pending,name=product,vendor='LocalCamHub',server_id=hashlib.sha256(url.encode()).hexdigest()[:16])
                result.update(release=data,product_name=product)
                pending.replace(self.base/'client-package.msi')
                info=self.base/'client-package.msi.json.tmp';info.write_text(json.dumps(result),encoding='utf-8');info.replace(self.base/'client-package.msi.json')
            except Exception:
                # ZIP remains usable; never advertise an old MSI for new settings.
                (self.base/'client-package.msi.json').unlink(missing_ok=True)
            finally:pending.unlink(missing_ok=True)
        if self.settings['mode']=='folder':
            destination=resolve_folder(self.settings['folder']);destination.mkdir(parents=True,exist_ok=True)
            for name in FILES:shutil.copyfile(self.folder/name,destination/name)
            pending=destination/(MANIFEST+'.tmp');pending.write_bytes(raw);pending.replace(destination/MANIFEST)
        return data


def install(app,base,config,admin,protect):
    from aiohttp import web
    service=Distribution(base,config,protect);app['client_distribution']=service
    async def settings(request):
        admin(request,request.method!='GET')
        async with service.lock:
            try:
                if request.method=='POST':
                    body=await request.json();await asyncio.to_thread(service.save,body)
                    if body.get('action')=='prepare':await asyncio.to_thread(service.prepare)
            except (ValueError,OSError):raise web.HTTPBadRequest(text='Impostazioni non salvate: verificare binario client, certificato e cartella di distribuzione.') from None
            return web.json_response(service.public())
    async def update(request):return web.json_response(service.public())
    async def download(request):
        current=service.current();name=request.match_info.get('name')
        if request.path.endswith('.msi'):
            if not service.msi_info():raise web.HTTPNotFound(text='Installer MSI non disponibile: usare il formato ZIP.')
            return web.FileResponse(service.base/'client-package.msi',headers={'Content-Disposition':'attachment; filename="Client-LAN.msi"'})
        if not current:raise web.HTTPNotFound(text='Pacchetto client non ancora preparato sul server.')
        if name is None:
            return web.FileResponse(service.base/'client-package.zip',headers={'Content-Disposition':'attachment; filename="Client-LAN.zip"'})
        if name not in FILES:raise web.HTTPNotFound()
        return web.FileResponse(service.folder/name)
    async def context(app):
        binary=service.base/'client-binary'/'avvia_vid.exe'
        if binary.is_file():
            try:
                async with service.lock:await asyncio.to_thread(service.prepare)
            except (OSError,ValueError):pass
        yield
    app.cleanup_ctx.append(context)
    app.router.add_get('/api/client-updates',settings);app.router.add_post('/api/client-updates',settings)
    app.router.add_get('/api/client-update',update)
    app.router.add_get('/api/client-package.msi',download);app.router.add_get('/api/client-package.zip',download);app.router.add_get('/api/client-package/{name}',download)
    return service
