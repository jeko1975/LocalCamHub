# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Nome e icona condivisi della webapp; immagini convertite in PNG, mai HTML/SVG."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import threading
from PIL import Image,ImageOps,UnidentifiedImageError

DEFAULT_NAME='LocalCamHub'
class BrandingError(ValueError):pass

def app_name(value):
    if not isinstance(value,str) or not value.strip() or len(value)>80 or any(ord(c)<32 for c in value):raise BrandingError('Inserisci un nome da 1 a 80 caratteri.')
    return value.strip()

def image_bytes(encoded):
    try:
        if not isinstance(encoded,str) or len(encoded)>700000:raise ValueError()
        raw=base64.b64decode(encoded,validate=True)
        if not raw or len(raw)>512*1024:raise ValueError()
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in ('PNG','JPEG','WEBP','ICO') or source.width*source.height>16000000:raise ValueError()
            image=ImageOps.exif_transpose(source).convert('RGBA');image.thumbnail((256,256))
            out=io.BytesIO();image.save(out,format='PNG',optimize=True)
            return base64.b64encode(out.getvalue()).decode('ascii')
    except (ValueError,OSError,UnidentifiedImageError,Image.DecompressionBombError):raise BrandingError('Usa un’immagine PNG, JPEG, WebP o ICO entro 512 KB e 16 megapixel.') from None

class Store:
    def __init__(self,path,protect=lambda p:None):
        self.path=Path(path);self.protect=protect;self.lock=threading.RLock();self.data={'name':DEFAULT_NAME,'icon':''};self.fault=False
        if self.path.exists():
            try:
                self.protect(self.path);data=json.loads(self.path.read_text('utf-8-sig'))
                if not isinstance(data,dict) or set(data)!={'name','icon'}:raise ValueError()
                name=app_name(data['name']);icon=data['icon']
                if not isinstance(icon,str) or len(icon)>700000:raise ValueError()
                if icon:
                    raw=base64.b64decode(icon,validate=True)
                    with Image.open(io.BytesIO(raw)) as image:
                        if image.format!='PNG' or image.width>256 or image.height>256:raise ValueError()
                        image.verify()
                self.data={'name':name,'icon':icon}
            except (OSError,ValueError,TypeError,KeyError,Image.DecompressionBombError):self.fault=True
    def snapshot(self):
        with self.lock:
            revision=hashlib.sha256(json.dumps(self.data,sort_keys=True).encode()).hexdigest()
            return {'name':self.data['name'],'revision':revision,'icon_url':'/api/access/branding/icon?v='+revision if self.data['icon'] else '/logo.png','has_icon':bool(self.data['icon']),'unavailable':self.fault}
    def icon(self):
        with self.lock:return base64.b64decode(self.data['icon']) if self.data['icon'] else None
    def update(self,body,guard=lambda:True):
        with self.lock:
            if not guard():raise PermissionError('Accesso amministratore revocato.')
            if body.get('revision')!=self.snapshot()['revision']:raise BrandingError('L’aspetto è cambiato: rileggi prima di salvare.')
            if type(body.get('reset',False)) is not bool or type(body.get('clear_icon',False)) is not bool:raise BrandingError('Impostazioni non valide.')
            if self.fault and not body.get('reset'):raise BrandingError('Configurazione non leggibile: ripristina l’aspetto iniziale.')
            if body.get('reset'):data={'name':DEFAULT_NAME,'icon':''}
            else:
                data={'name':app_name(body.get('name')),'icon':self.data['icon']}
                if body.get('clear_icon'):data['icon']=''
                if body.get('image') is not None:data['icon']=image_bytes(body['image'])
            self.path.parent.mkdir(parents=True,exist_ok=True);temp=self.path.with_name(self.path.name+'.'+secrets.token_hex(8)+'.tmp')
            try:
                temp.touch(exist_ok=False);self.protect(temp)
                with temp.open('w',encoding='utf-8',newline='\n') as out:json.dump(data,out);out.flush();os.fsync(out.fileno())
                if not guard():raise PermissionError('Accesso amministratore revocato.')
                os.replace(temp,self.path);self.data=data;self.fault=False
            finally:temp.unlink(missing_ok=True)
            return self.snapshot()
