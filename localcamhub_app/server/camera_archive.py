# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Archivio SD incrementale, disattivato di default, una telecamera per volta."""
from __future__ import annotations
import asyncio
import configparser
from contextlib import contextmanager,closing
from datetime import datetime,timedelta
import hashlib
import json
import logging
import time
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import uuid
from localcamhub_app.cameras import sd_recordings as sd
from localcamhub_app.cameras import ip_cameras

LOG=logging.getLogger('localcamhub.archive')
# Distinct periodic cycles in which the same SD clip may fail before it is abandoned.
PERIODIC_FAILURE_LIMIT=3
# Giorni all'indietro oltre i quali il recupero periodico SD non scende: un cursore piu' vecchio
# salta in avanti. Il 30/11/2026 i cursori erano fermi al 27/10 e al 13/11: ogni ciclo scaricava
# un giorno di filmati gia' fuori dai 14 giorni di conservazione delle targhe, che l'analisi
# scartava e la quota toglieva subito. Il recupero manuale di una data resta libero.
PERIODIC_MAX_BACKLOG_DAYS=14

DEFAULT={'enabled':False,'directory':'','times':['09:00','17:00'],'weekdays':[0,1,2,3,4],
         'max_gb':100,'live_max_gb':100,'initial_days':7,'sd_cameras':None,'live_enabled':False,'live_format':'mp4','live_cameras':[],
         'live_motion_cameras':[],'live_motion_sensitivity':60,'live_motion_padding':15}

class ArchiveError(ValueError):pass

def normalize(body):
    if not isinstance(body,dict):raise ArchiveError('Configurazione archivio non valida.')
    result={**DEFAULT,**{k:v for k,v in body.items() if k in DEFAULT}}
    if 'live_max_gb' not in body:result['live_max_gb']=result['max_gb']
    if not isinstance(result['enabled'],bool) or not isinstance(result['live_enabled'],bool):raise ArchiveError('Attivazione non valida.')
    if result['live_format'] not in ('mp4','mkv'):raise ArchiveError('Formato non valido.')
    selected=result['sd_cameras']
    if selected is not None and (not isinstance(selected,list) or len(selected)>64 or any(not isinstance(n,str) or not re.fullmatch(r'[a-z0-9_-]{1,60}',n) for n in selected) or len(set(selected))!=len(selected)):raise ArchiveError('Telecamere SD non valide.')
    result['sd_cameras']=None if selected is None else list(selected)
    if result['enabled'] and selected==[]:raise ArchiveError('Scegliere almeno una telecamera microSD.')
    cameras=result['live_cameras']
    if not isinstance(cameras,list) or len(cameras)>64 or any(not isinstance(n,str) or not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,60}-[1-4]',n) for n in cameras) or len(set(cameras))!=len(cameras):raise ArchiveError('Telecamere da registrare non valide.')
    result['live_cameras']=list(cameras)
    motion=result['live_motion_cameras']
    if not isinstance(motion,list) or len(motion)>64 or any(not isinstance(n,str) or not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,60}-[1-4]',n) for n in motion) or len(set(motion))!=len(motion):raise ArchiveError('Telecamere movimento non valide.')
    result['live_motion_cameras']=list(motion)
    if result['live_enabled'] and not cameras:raise ArchiveError('Scegliere almeno una telecamera da registrare.')
    for key,low,high in (('max_gb',1,100000),('live_max_gb',1,100000),('initial_days',1,365),('live_motion_sensitivity',1,100),('live_motion_padding',0,120)):
        try:
            if isinstance(result[key],bool):raise ValueError()
            result[key]=int(result[key])
            if not low<=result[key]<=high:raise ValueError()
        except (TypeError,ValueError):raise ArchiveError('Spazio o giorni di recupero non validi.') from None
    times=result['times'];days=result['weekdays']
    if not isinstance(times,list) or not times or len(times)>24 or any(not isinstance(t,str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',t) for t in times):raise ArchiveError('Inserire almeno un orario nel formato HH:MM.')
    if not isinstance(days,list) or not days or any(type(d) is not int or d not in range(7) for d in days):raise ArchiveError('Selezionare almeno un giorno della settimana.')
    result['times']=sorted(set(times));result['weekdays']=sorted(set(days))
    folder=result['directory']
    if not isinstance(folder,str) or any(c in folder for c in ('\x00','\r','\n')) or len(folder)>240:raise ArchiveError('Cartella non valida.')
    result['directory']=folder.strip()
    if folder:
        path=Path(folder)
        if not path.is_absolute() or path==Path(path.anchor):raise ArchiveError('Scegliere una cartella dedicata con percorso completo sul server.')
    if (result['enabled'] or result['live_enabled']) and not result['directory']:raise ArchiveError('Scegliere la cartella prima di attivare l’archivio.')
    return result

def calendar_windows(start,end):
    """Server-local calendar midnights, converted separately across DST changes."""
    after=start.astimezone(sd.UTC);end=end.astimezone(sd.UTC)
    while after<end:
        tomorrow=after.astimezone().date()+timedelta(days=1)
        boundary=datetime.combine(tomorrow,datetime.min.time()).astimezone(sd.UTC)
        until=min(end,boundary)
        if until<=after:raise ValueError('Confine giorno locale non valido.')
        yield after,until
        after=until


class Archive:
    def __init__(self,base,rows,provider=sd):
        self.base=Path(base);self.rows=rows;self.provider=provider
        self.config_path=self.base/'camera_archive.ini';self.db_path=self.base/'camera_archive.sqlite3'
        self.transfer=threading.Lock();self.stop=threading.Event();self.cancel=threading.Event();self.config_lock=threading.RLock()
        self.storage_lock=threading.RLock();self.reservations={};self.reservation_kinds={};self.readers=set();self.read_leases={};self.live_busy=False
        self.state={'running':False,'camera':'','message':'Archivio automatico disattivato','downloaded':0,'errors':0}
        self.config=self.load();self.motion_revision=0;self.sd_revision=0
    def load(self):
        if not self.config_path.exists():return normalize({'sd_cameras':[]})
        p=configparser.ConfigParser(interpolation=None)
        try:
            p.read(self.config_path,encoding='utf-8-sig');r=p['archive']
            return normalize({'enabled':r.getboolean('enabled',False),'directory':r.get('directory',''),
                'times':[v.strip() for v in r.get('times','09:00,17:00').split(',') if v.strip()],
                'weekdays':[int(v.strip()) for v in r.get('weekdays','0,1,2,3,4').split(',') if v.strip()],
                'max_gb':r.get('max_gb','100'),'live_max_gb':r.get('live_max_gb',r.get('max_gb','100')),'initial_days':r.get('initial_days','7'),'sd_cameras':None if 'sd_cameras' not in r or r.get('sd_cameras')=='*' else [v.strip() for v in r.get('sd_cameras','').split(',') if v.strip()],
                'live_enabled':r.getboolean('live_enabled',False),'live_format':r.get('live_format','mp4'),
                'live_cameras':[v.strip() for v in r.get('live_cameras','').split(',') if v.strip()],
                'live_motion_cameras':[v.strip() for v in r.get('live_motion_cameras','').split(',') if v.strip()],
                'live_motion_sensitivity':r.get('live_motion_sensitivity','60'),
                'live_motion_padding':r.get('live_motion_padding','15')})
        except (OSError,ValueError,KeyError,configparser.Error):
            self.state['message']='Configurazione archivio non valida: funzione disattivata.'
            return normalize({})
    @contextmanager
    def database(self):
        db=sqlite3.connect(self.db_path,timeout=20)
        db.executescript('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);'
                         'CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, camera TEXT, start TEXT, end TEXT, path TEXT, size INTEGER, removed INTEGER DEFAULT 0);'
                         'CREATE TABLE IF NOT EXISTS slots (slot TEXT PRIMARY KEY);')
        db.execute('CREATE TABLE IF NOT EXISTS periodic_sd_files (id TEXT PRIMARY KEY,lens TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS live_files (id TEXT PRIMARY KEY,lens TEXT,format TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS replay_failures (slot TEXT,id TEXT,reason TEXT,PRIMARY KEY(slot,id))')
        try:
            with db:yield db
        finally:db.close()
    def save(self,body):
        if not isinstance(body,dict):raise ArchiveError('Configurazione non valida.')
        config=normalize({**self.config,**body})
        rows=self.rows()
        if config['sd_cameras'] is not None and any(n not in rows or rows[n].get('provider','hikvision')!='hikvision' for n in config['sd_cameras']):raise ArchiveError('Telecamere SD non disponibili.')
        with self.config_lock,self.storage_lock:
            old=self.config
            if not config['directory'] and getattr(self,'plate_recordings',lambda:())():raise ArchiveError('Disattivare prima la registrazione nelle impostazioni targhe.')
            if (self.state['running'] or self.live_busy or self.reservations or self.read_leases) and config['directory']!=old['directory']:raise ArchiveError('Disattivare le copie e la registrazione, poi attendere prima di cambiare cartella.')
            for kind in ('sd','live'):
                if self.reserved(kind)>self.pool_limit(kind,config):raise ArchiveError('Arrestare le registrazioni prima di ridurre la quota.')
            if config['enabled'] or config['live_enabled']:
                root=self.prepare_directory(config)
                with self.database() as db:
                    for kind in ('sd','live'):self.make_room(db,root,self.pool_limit(kind,config),kind=kind)
            p=configparser.ConfigParser(interpolation=None)
            p['archive']={k:('true' if v else 'false') if isinstance(v,bool) else ','.join(map(str,v)) if isinstance(v,list) else '*' if k=='sd_cameras' and v is None else str(v) for k,v in config.items()}
            temp=self.config_path.with_suffix('.ini.tmp')
            with temp.open('w',encoding='utf-8-sig') as f:p.write(f)
            temp.replace(self.config_path)
            with self.database() as db:
                if config['directory']!=old['directory']:
                    # Nuova cartella = nuovo inventario. I file della precedente restano al loro posto.
                    db.execute('DELETE FROM files');db.execute('DELETE FROM live_files');db.execute('DELETE FROM periodic_sd_files');db.execute('DELETE FROM meta');db.execute('DELETE FROM slots')
                if config['enabled'] and not old['enabled']:
                    now=datetime.now(sd.UTC)
                    db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',('initial_cutoff',sd.stamp(now-timedelta(days=config['initial_days']))))
            if any(config[k]!=old[k] for k in ('directory','live_motion_cameras','live_motion_sensitivity','live_motion_padding')):self.motion_revision+=1
            if any(config[k]!=old[k] for k in ('enabled','sd_cameras','directory')):
                self.sd_revision+=1
                if self.state.get('running') and not self.state.get('slot','').startswith('plate-replay:'):self.cancel.set()
            self.config=config
            if not config['enabled'] and not self.state.get('slot','').startswith('plate-replay:'):self.cancel.set()
            self.state['message']='Archivio automatico attivo' if config['enabled'] else 'Archivio automatico disattivato'
        return config
    def prepare_directory(self,config,cleanup=False):
        chosen=Path(config['directory'])
        if chosen.is_symlink() or chosen.is_junction():raise ArchiveError('Scegliere una cartella reale sul server.')
        root=chosen.resolve()
        if root.is_symlink():raise ArchiveError('Scegliere una cartella reale sul server.')
        root.mkdir(parents=True,exist_ok=True)
        marker=root/'.localcamhub-archive'
        if not marker.exists():
            if any(root.iterdir()):raise ArchiveError('La cartella deve essere vuota o già appartenere all’archivio Meet.')
            marker.write_text('LocalCamHub event archive v1\n',encoding='ascii')
        if marker.read_text('ascii')!='LocalCamHub event archive v1\n':raise ArchiveError('Cartella archivio non riconosciuta.')
        probe=root/('.write-test-'+uuid.uuid4().hex);probe.write_bytes(b'');probe.unlink()
        if cleanup:
            with self.storage_lock:
                for partial in root.glob('*/*/*.part'):
                    relative=partial.relative_to(root).as_posix()
                    match=re.fullmatch(r'([a-z0-9_-]+/\d{8}/)([a-f0-9]{64})(?:\.sdk|\.capture)?\.part',relative)
                    if not match or match[2] in self.reservations or not partial.is_file() or partial.is_symlink():continue
                    try:self.owned_path(root,match[1]+match[2]+'.mp4')
                    except ArchiveError:continue
                    partial.unlink(missing_ok=True)
        return root
    def owned_path(self,root,relative):
        path=root/relative
        if not re.fullmatch(r'[a-z0-9_-]+/\d{8}/[a-f0-9]{64}\.(?:mp4|mkv|jpg)',relative):raise ArchiveError('Percorso video non valido.')
        if path.is_symlink() or path.is_junction() or any(parent.is_symlink() or parent.is_junction() for parent in (path.parent,path.parent.parent)) or not path.resolve().is_relative_to(root.resolve()):raise ArchiveError('Percorso video fuori dall’archivio.')
        return path
    def pool_limit(self,kind='sd',config=None):
        if kind not in ('sd','live'):raise ArchiveError('Tipo di archivio non valido.')
        config=self.config if config is None else config
        return config['live_max_gb' if kind=='live' else 'max_gb']*1024**3
    def reserved(self,kind=None):
        return sum(value for ident,value in self.reservations.items() if kind is None or self.reservation_kinds.get(ident,'sd')==kind)
    def _usage(self,db,root):
        # Unclassified/foreign files count conservatively in both pools. They are
        # never rotation candidates. A single scan also tracks active partials so
        # the physical-space guard does not double-charge their already written bytes.
        known={relative:('live' if live and not relative.endswith('.jpg') else 'sd')
               for relative,live in db.execute('SELECT f.path,l.id FROM files f LEFT JOIN live_files l ON l.id=f.id WHERE f.removed=0')}
        result={'all':0,'sd':0,'live':0,'pending':0}
        for path in root.rglob('*'):
            try:
                if not path.is_file() or path.is_symlink() or path.name=='.localcamhub-archive':continue
                relative=path.relative_to(root).as_posix()
                partial=re.fullmatch(r'[a-z0-9_-]+/\d{8}/([a-f0-9]{64})(?:\.sdk|\.capture)?\.part',relative)
                size=path.stat().st_size
                if partial and partial[1] in self.reservations:
                    result['pending']+=size;continue
                result['all']+=size
                kind=known.get(relative)
                for pool in ('sd','live'):
                    if kind is None or kind==pool:result[pool]+=size
            except FileNotFoundError:
                # A producer can close/rename a file between is_file and stat.
                continue
        return result
    def usage(self,db,root,kind=None):
        if kind is not None:self.pool_limit(kind)
        return self._usage(db,root)['all' if kind is None else kind]
    def make_room(self,db,root,limit,reserve=0,*,kind='sd'):
        with self.storage_lock:return self._make_room(db,root,limit,reserve,kind=kind)
    def _make_room(self,db,root,limit,reserve=0,*,kind='sd',global_limit=None,usage=None):
        self.pool_limit(kind)
        stats=self._usage(db,root) if usage is None else usage
        total=stats[kind];global_total=stats['all']
        pool_reserve=reserve+self.reserved(kind);global_reserve=reserve+self.reserved()
        def enough():return total+pool_reserve<=limit and (global_limit is None or global_total+global_reserve<=global_limit)
        # JPEG history is removed only by explicit recognition expiry/rollback.
        # Quota rotation never crosses into the other video pool, even under disk pressure.
        relation='IS NOT NULL' if kind=='live' else 'IS NULL'
        records=db.execute("SELECT f.id,f.path,f.size FROM files f LEFT JOIN live_files l ON l.id=f.id WHERE f.removed=0 AND (f.path LIKE '%.mp4' OR f.path LIKE '%.mkv') AND l.id "+relation+" ORDER BY f.start,f.id").fetchall()
        for ident,relative,size in records:
            if enough():break
            if ident in self.readers or ident in self.read_leases.values():continue
            path=self.owned_path(root,relative)
            actual=path.stat().st_size if path.is_file() else 0
            try:path.unlink(missing_ok=True)
            except PermissionError:continue
            total-=actual;global_total-=actual;LOG.info('archive_rotation_removed id=%s bytes=%d',ident,actual)
            db.execute('UPDATE files SET removed=1,size=0 WHERE id=?',(ident,));db.commit()
        if not enough():raise ArchiveError('Spazio insufficiente: ritagli targhe, video in uso o altri file occupano la quota disponibile.')
        return total
    def acquire_read_lease(self,ident):
        token=uuid.uuid4().hex
        with self.storage_lock:self.read_leases[token]=ident
        return token
    def release_read_lease(self,token):
        with self.storage_lock:self.read_leases.pop(token,None)
    def notify_file(self,callback,ident,camera,event,path,deferred=False):
        with self.reading(ident):
            if not deferred:return callback(ident,camera,event,path)
            lease=self.acquire_read_lease(ident)
            try:
                accepted=callback(ident,camera,event,path,lease)
                if accepted is False:self.release_read_lease(lease)
                return accepted
            except BaseException:self.release_read_lease(lease);raise
    @contextmanager
    def reading(self,ident):
        with self.storage_lock:self.readers.add(ident)
        try:yield
        finally:
            with self.storage_lock:self.readers.discard(ident)
    def reserve_space(self,root,ident,desired,*,kind='sd'):
        with self.config_lock,self.storage_lock:
            limit=self.pool_limit(kind)
            if self.stop.is_set():raise ArchiveError('Server in arresto.')
            if Path(self.config['directory']).resolve()!=root.resolve():raise ArchiveError('Destinazione cambiata.')
            if ident in self.reservations:raise ArchiveError('Prenotazione gia attiva.')
            with self.database() as db:
                stats=self._usage(db,root)
                physical_limit=max(0,shutil.disk_usage(root).free+stats['all']+stats['pending']-64*1024**2)
                budget=min(int(desired),limit-self.reserved(kind),physical_limit-self.reserved())
                if budget<2*1024**2:raise ArchiveError('Quota occupata dai trasferimenti in corso: in attesa di spazio.')
                self._make_room(db,root,limit,reserve=budget,kind=kind,global_limit=physical_limit,usage=stats)
            self.reservations[ident]=budget;self.reservation_kinds[ident]=kind
            return budget
    def release_space(self,ident):
        with self.storage_lock:
            self.reservations.pop(ident,None);self.reservation_kinds.pop(ident,None)
    def check_space(self,ident,size):
        with self.storage_lock:
            if size>self.reservations.get(ident,0):raise ArchiveError('Filmato oltre lo spazio riservato.')
    def finish_file(self,db,root,ident,camera,start,end,temp,relative,size,lens=None,pin=False,lease=False,sd_lens=None):
        with self.storage_lock:
            kind=self.reservation_kinds.get(ident,'sd')
            if sd_lens is not None and (kind!='sd' or not re.fullmatch(r'[1-9]\d?',str(sd_lens))):raise ArchiveError('Origine SD non valida.')
            if (lens is not None)!=(kind=='live'):raise ArchiveError('Prenotazione e origine del video non corrispondono.')
            self.check_space(ident,size)
            if temp.stat().st_size!=size:raise ArchiveError('Dimensione del filmato non valida.')
            # Keep the typed reservation through quota validation, publication and
            # inventory commit: the active .part must never be charged to the other pool.
            self.make_room(db,root,self.pool_limit(kind),kind=kind)
            target=self.owned_path(root,relative)
            temp.replace(target)
            db.execute('INSERT INTO files (id,camera,start,end,path,size) VALUES (?,?,?,?,?,?)',(ident,camera,start,end,relative,size))
            if sd_lens is not None:db.execute('INSERT INTO periodic_sd_files VALUES (?,?)',(ident,str(sd_lens)))
            if lens is not None:db.execute('INSERT INTO live_files VALUES (?,?,?)',(ident,str(lens),target.suffix[1:]))
            db.commit()
            self.release_space(ident)
            if pin:self.readers.add(ident)
            return self.acquire_read_lease(ident) if lease else None
    def periodic_lens(self,camera,event):
        row=self.rows().get(camera)
        if row is None:return None
        lenses={name.rsplit('-',1)[-1] for name in ip_cameras.channels({camera:row})}
        explicit=event.get('lens')
        token=re.fullmatch(r'NativeRecording_(\d+)',str(event.get('token','')))
        explicit=explicit if explicit is not None else token[1] if token else event.get('channel')
        if explicit is not None:return str(explicit) if str(explicit) in lenses else None
        return next(iter(lenses)) if len(lenses)==1 else None
    def sd_selected(self,camera,config=None):
        c=self.config if config is None else config
        return c.get('enabled') is True and (c.get('sd_cameras') is None or camera in c['sd_cameras'])
    def sd_postprocess_file(self,ident):
        if not re.fullmatch('[a-f0-9]{64}',ident or ''):return None
        with self.config_lock,self.storage_lock:
            if not self.config['directory']:return None
            with self.database() as db:
                row=db.execute('SELECT f.path,f.camera,f.start,f.end,s.lens FROM files f JOIN periodic_sd_files s ON s.id=f.id LEFT JOIN live_files l ON l.id=f.id WHERE f.id=? AND f.removed=0 AND l.id IS NULL',(ident,)).fetchone()
            if not row or not row[0].endswith('.mp4'):return None
            path=self.owned_path(Path(self.config['directory']),row[0])
            return (path,*row[1:]) if path.is_file() else None
    def periodic_failure_abandoned(self,db,camera,ident,reason,slot):
        # 2026-11-30: an SD clip failing in PERIODIC_FAILURE_LIMIT distinct periodic cycles no
        # longer holds the cursor. A single always-incomplete tail clip used to stop it for weeks,
        # so nothing new was ever fetched again.
        # Value "count|cycle": the same clip seen in several windows of one cycle counts once.
        key='sd_failures:'+ident
        row=db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        count,_,last=(row[0] if row else '0|').partition('|')
        count=int(count) if count.isdigit() else 0
        if last!=slot:
            count+=1;db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(key,str(count)+'|'+slot));db.commit()
        if count<PERIODIC_FAILURE_LIMIT:return False
        LOG.warning('archive_download_abandoned camera=%s id=%s reason=%s attempts=%d',camera,ident,reason,count)
        return True
    def ordinary_start(self,db,camera,now):
        key='initial_cutoff:'+camera
        previous=db.execute('SELECT value FROM meta WHERE key=?',('cursor:'+camera,)).fetchone()
        cutoff=db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        if not cutoff:
            value=sd.instant(previous[0])-timedelta(minutes=10) if previous else now-timedelta(days=self.config['initial_days'])
            db.execute('INSERT INTO meta VALUES (?,?)',(key,sd.stamp(value)));db.commit()
            cutoff=(sd.stamp(value),)
        return sd.instant(cutoff[0])
    def motion_file(self,ident):
        # No scan or replay: only a just-published, explicitly queued live id.
        if not re.fullmatch('[a-f0-9]{64}',ident or ''):return None
        with self.config_lock,self.storage_lock:
            if not self.config['directory']:return None
            with self.database() as db:
                row=db.execute('SELECT f.path,f.camera,f.start,f.end,l.lens FROM files f JOIN live_files l ON l.id=f.id WHERE f.id=? AND f.removed=0',(ident,)).fetchone()
            if not row or not row[0].endswith(('.mp4','.mkv')):return None
            path=self.owned_path(Path(self.config['directory']),row[0])
            return (path,*row[1:]) if path.is_file() else None
    def prune_motion_file(self,ident,lease,revision,name,padding):
        # An analysis decision cannot override readers, another lease, config
        # changes or a known plate event. Errors always keep the video.
        with self.config_lock,self.storage_lock:
            if self.stop.is_set() or revision!=self.motion_revision or name not in self.config['live_motion_cameras']:return 0
            if self.read_leases.get(lease)!=ident or ident in self.readers or any(k!=lease and v==ident for k,v in self.read_leases.items()):return 0
            record=self.motion_file(ident)
            if not record:return 0
            path,camera,start,end,lens=record
            if name!='cam-ip-'+camera+'-'+lens:return 0
            plate_db=self.base/'plate_events.sqlite3'
            if plate_db.exists():
                try:
                    after=sd.stamp(sd.instant(start)-timedelta(seconds=padding))
                    before=sd.stamp(sd.instant(end)+timedelta(seconds=padding))
                    with closing(sqlite3.connect(plate_db.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as plates:
                        plates.execute('PRAGMA query_only=ON')
                        if plates.execute("SELECT 1 FROM plates p LEFT JOIN plate_media m ON m.id=p.id WHERE p.camera=? AND julianday(p.time)>=julianday(?) AND julianday(p.time)<=julianday(?) AND COALESCE(m.lens,'1')=? LIMIT 1",(camera,after,before,lens)).fetchone():return 0
                except (OSError,ValueError,sqlite3.Error):return 0
            # Re-read inventory under the same storage lock as ordinary rotation.
            with self.database() as db:
                row=db.execute('SELECT path FROM files WHERE id=? AND removed=0',(ident,)).fetchone()
                if not row or self.owned_path(Path(self.config['directory']),row[0])!=path:return 0
                try:
                    size=path.stat().st_size
                    path.unlink()
                except OSError:return 0
                db.execute('UPDATE files SET removed=1,size=0 WHERE id=?',(ident,))
            LOG.info('motion_segment_removed bytes=%d',size)
            return size

    def save_snapshot(self,camera,stamp,data,*,max_bytes=512*1024):
        # Le fotografie condividono inventario e quota, ma scadono solo con la lettura targa.
        if not re.fullmatch(r'[a-z0-9_-]{1,90}',camera) or (type(max_bytes) is not int or not 4<=max_bytes<=3*1024**2) or not 4<=len(data)<=max_bytes or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):raise ArchiveError('Ritaglio non valido.')
        with self.config_lock:
            if not self.config['directory']:self.save({'directory':str((self.base/'recordings').resolve())})
            root=self.prepare_directory(self.config)
            ident=uuid.uuid4().hex+uuid.uuid4().hex
            relative=camera+'/'+sd.instant(stamp).strftime('%Y%m%d')+'/'+ident+'.jpg'
            path=self.owned_path(root,relative);path.parent.mkdir(parents=True,exist_ok=True)
            temp=path.with_suffix('.part')
            self.reserve_space(root,ident,max(2*1024**2,len(data)+64*1024))
            try:
                temp.write_bytes(data)
                with self.database() as db:self.finish_file(db,root,ident,camera,stamp,stamp,temp,relative,len(data))
            finally:temp.unlink(missing_ok=True);self.release_space(ident)
            return ident
    def snapshot_path(self,ident):
        if not self.config['directory'] or not re.fullmatch('[a-f0-9]{64}',ident or ''):return None
        with self.database() as db:row=db.execute("SELECT path FROM files WHERE id=? AND removed=0 AND path LIKE '%.jpg'",(ident,)).fetchone()
        if not row:return None
        path=self.owned_path(Path(self.config['directory']),row[0])
        return path if path.is_file() else None
    def remove_snapshot(self,ident):
        with self.config_lock,self.storage_lock:
            path=self.snapshot_path(ident)
            if path:
                try:path.unlink(missing_ok=True)
                except PermissionError:return
            with self.database() as db:db.execute("UPDATE files SET removed=1,size=0 WHERE id=? AND path LIKE '%.jpg'",(ident,))
    def video_at(self,camera,stamp,lens=''):
        if not self.config['directory']:return None
        stamp=sd.stamp(sd.instant(stamp))
        with self.database() as db:
            records=db.execute("SELECT f.id,f.start,f.end,f.path FROM files f LEFT JOIN live_files l ON l.id=f.id WHERE f.camera=? AND f.removed=0 AND f.start<=? AND f.end>? AND (f.path LIKE '%.mp4' OR f.path LIKE '%.mkv') AND (l.lens IS NULL OR l.lens=?) ORDER BY CASE WHEN l.id IS NULL THEN 1 ELSE 0 END,f.start DESC LIMIT 20",(camera,stamp,stamp,str(lens))).fetchall()
        for ident,start,end,relative in records:
            if self.owned_path(Path(self.config['directory']),relative).is_file():return {'id':ident,'start':start,'end':end,'_archive':relative,'_directory':self.config['directory']}
        return None
    def config_status(self):
        return {'config':dict(self.config),'status':dict(self.state)}
    def due_slot(self,now):
        c=self.config
        if not c['enabled'] or now.weekday() not in c['weekdays']:return None
        with self.database() as db:
            for value in c['times']:
                # Non eseguire le ore precedenti all'attivazione. Controllo con finestra di 60 s.
                if now.strftime('%H:%M')!=value:continue
                slot=now.strftime('%Y-%m-%d')+'T'+value
                if db.execute('SELECT 1 FROM slots WHERE slot=?',(slot,)).fetchone() is None:return slot
        return None
    def resume_slot(self,now):
        # 01/12/2026: un ciclo ordinario interrotto (riavvio, aggiornamento) o saltato a server spento
        # riparte all'avvio, una volta: l'orario piu' recente gia' passato nelle ultime 24 ore, se non
        # risulta concluso ('cycle_done'). Solo se l'archivio ha gia' lavorato (esiste un cursore),
        # cosi' una prima attivazione non recupera gli orari precedenti.
        c=self.config
        if not c['enabled']:return None
        candidates=[]
        for back in (0,1):
            day=now-timedelta(days=back)
            if day.weekday() not in c['weekdays']:continue
            for value in c['times']:
                hour,minute=(int(x) for x in value.split(':'))
                moment=day.replace(hour=hour,minute=minute,second=0,microsecond=0)
                if moment<=now and now-moment<timedelta(days=1):candidates.append((moment,moment.strftime('%Y-%m-%d')+'T'+value))
        if not candidates:return None
        slot=max(candidates)[1]
        with self.database() as db:
            done=db.execute("SELECT value FROM meta WHERE key='cycle_done'").fetchone()
            worked=db.execute("SELECT 1 FROM meta WHERE key LIKE 'cursor:%' LIMIT 1").fetchone()
        if not worked or (done and done[0]==slot):return None
        return slot
    def deployment_interruption(self,error):
        if not isinstance(error,sd.WorkerInterruptedError) or not (self.base.parent/'_deploy'/'staging'/self.base.name).is_dir():return False
        self.state.update(deployment_interrupted=True,message='Copia sospesa per aggiornamento: riprendera al riavvio')
        LOG.info('archive_deployment_interrupted reason=worker_exit')
        return True
    def cycle(self,slot,*,cameras=None,start_at=None,end_at=None,on_file=None,deferred_on_file=False,new_files_only=False):
        manual=cameras is not None
        if not self.transfer.acquire(blocking=False):return False
        try:
            diagnostic_cycle=None;diagnostic_case=0
            try:
                token=sd.next_diagnostic_cycle()
                if type(token) is int and 1<=token<=2**63-1:diagnostic_cycle=token
            except Exception:pass
            c=dict(self.config)
            if not c['enabled'] and not manual:return False
            if not manual or not deferred_on_file:self.cancel.clear()
            root=self.prepare_directory(c,cleanup=True);limit=c['max_gb']*1024**3
            self.state.update(running=True,cycle_id=uuid.uuid4().hex,slot=slot,camera='',downloaded=0,errors=0,deployment_interrupted=False,message='Scaricamento in corso')
            LOG.info('archive_cycle manual=%s selected_cameras=%d quota_gb=%d',manual,len(cameras) if manual else len(self.rows()),c['max_gb'])
            with self.database() as db:
                db.execute('INSERT OR IGNORE INTO slots VALUES (?)',(slot,));db.commit()
                if manual:self.state['errors']=db.execute('SELECT COUNT(*) FROM replay_failures WHERE slot=?',(slot,)).fetchone()[0]
                cutoff=db.execute("SELECT value FROM meta WHERE key='initial_cutoff'").fetchone()
                start=start_at if manual else sd.instant(cutoff[0]) if cutoff else datetime.now(sd.UTC)-timedelta(days=c['initial_days'])
                self.make_room(db,root,limit)
                rows=self.rows()
                def process(camera,row,after,until,cursor):
                    # Una finestra: 'ok' scaricata tutta, 'failed' qualche filmato da riprovare,
                    # 'abort' telecamera da lasciare per questo ciclo, 'stop' arresto, 'deploy' aggiornamento.
                    nonlocal diagnostic_case
                    LOG.info('archive_scan camera=%s start=%s end=%s',camera,sd.stamp(after),sd.stamp(until))
                    events=self.provider.Device(row).discover().list_events(after,until)
                    LOG.info('archive_scan_complete camera=%s events=%d',camera,len(events))
                    failed=False
                    for event in events:
                        if self.stop.is_set() or self.cancel.is_set():return 'stop'
                        ident=hashlib.sha256((camera+event['id']).encode()).hexdigest()
                        existing=db.execute('SELECT path,removed FROM files WHERE id=?',(ident,)).fetchone()
                        if existing:
                            if on_file and not new_files_only and not existing[1]:
                                path=self.owned_path(root,existing[0])
                                if path.is_file():
                                    self.notify_file(on_file,ident,camera,event,path,deferred_on_file)
                            continue
                        if manual and db.execute('SELECT 1 FROM replay_failures WHERE slot=? AND id=?',(slot,ident)).fetchone():failed=True;continue
                        if not manual and not self.sd_selected(camera):return 'abort'
                        admission=getattr(self,'periodic_sd_admit',None) if new_files_only else None
                        if admission and admission(ident,camera,event) is False:return 'abort'
                        diagnostic_case+=1
                        try:
                            relative=camera+'/'+sd.instant(event['start']).strftime('%Y%m%d')+'/'+ident+'.mp4'
                            path=self.owned_path(root,relative);path.parent.mkdir(parents=True,exist_ok=True)
                            # Il file temporaneo non puo' superare il budget rimasto; lascia margine al volume.
                            budget=self.reserve_space(root,ident,max(16*1024**2,int(event.get('native_size',0))*4+16*1024**2))
                            temp=path.with_suffix('.part')
                            try:
                                size=self.provider.download(row,event,temp,self.base/'ffmpeg.exe',budget,stop=self.cancel,progress=lambda size:self.check_space(ident,size))
                                self.finish_file(db,root,ident,camera,event['start'],event['end'],temp,relative,size,**({'pin':True} if on_file else {}),**({'sd_lens':self.periodic_lens(camera,event)} if new_files_only else {}))
                            finally:temp.unlink(missing_ok=True);self.release_space(ident)
                            self.state['downloaded']+=1;LOG.info('archive_download_complete camera=%s id=%s bytes=%d',camera,ident,size)
                            if on_file:
                                self.notify_file(on_file,ident,camera,event,path,deferred_on_file)
                        except (sd.RecordingError,ArchiveError,OSError,ValueError) as error:
                            if self.deployment_interruption(error):return 'deploy'
                            if self.stop.is_set() or self.cancel.is_set():return 'stop'
                            reason=sd.error_reason(error)
                            if diagnostic_cycle is None:
                                LOG.warning('archive_download_failed camera=%s id=%s error_class=%s reason=%s',camera,ident,type(error).__name__,reason)
                            else:
                                LOG.warning('archive_download_failed camera=%s id=%s error_class=%s reason=%s diagnostic_cycle=%d diagnostic_case=%d',camera,ident,type(error).__name__,reason,diagnostic_cycle,diagnostic_case)
                                try:sd.log_event_failure(error,diagnostic_cycle,diagnostic_case)
                                except Exception:pass
                            self.state['errors']+=1
                            if manual:failed=True;db.execute('INSERT OR IGNORE INTO replay_failures VALUES (?,?,?)',(slot,ident,reason));db.commit()
                            elif not self.periodic_failure_abandoned(db,camera,ident,reason,slot):failed=True
                        finally:
                            if new_files_only and getattr(self,'periodic_sd_abandon',None):self.periodic_sd_abandon(ident)
                    if self.stop.is_set() or self.cancel.is_set():return 'stop'
                    # Nel recupero manuale i fallimenti restano in replay_failures e il cursore avanza comunque.
                    if manual:db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(cursor,sd.stamp(until)));db.commit()
                    return 'failed' if failed else 'ok'
                def camera_failed(camera,error):
                    LOG.warning('archive_camera_failed camera=%s error_class=%s reason=%s',camera,type(error).__name__,sd.error_reason(error));self.state['errors']+=1
                    self.state['message']='Una telecamera non disponibile: riproverà al prossimo orario.'
                def interrupted():
                    if not manual:db.execute('DELETE FROM slots WHERE slot=?',(slot,));db.commit()
                    return False
                if manual:
                    for camera,row,window_start,window_end in ((camera,row,begin,finish) for begin,finish in calendar_windows(start,end_at) for camera,row in rows.items()):
                        if self.stop.is_set() or self.cancel.is_set():break
                        if camera not in cameras:continue
                        if not row['enabled'] or not row['host'] or not row['password'] or row.get('provider','hikvision')!='hikvision':continue
                        self.state['camera']=row['label'];now=window_end
                        cursor='replay_cursor:'+slot+':'+camera
                        previous=db.execute('SELECT value FROM meta WHERE key=?',(cursor,)).fetchone()
                        after=max(window_start,sd.instant(previous[0])) if previous else window_start
                        try:
                            # Finestre giornaliere limitano la memoria e consentono riprese dopo interruzione.
                            if after<now and not self.stop.is_set() and not self.cancel.is_set():
                                if process(camera,row,after,now,cursor)=='deploy':return interrupted()
                        except (sd.RecordingError,ArchiveError,OSError,ValueError) as error:
                            if self.deployment_interruption(error):return interrupted()
                            camera_failed(camera,error)
                else:
                    # 01/12/2026: le giornate piu' recenti prima dell'arretrato. Per ogni telecamera le
                    # finestre giornaliere vanno dal cursore a adesso; si scorrono dalla piu' recente alla
                    # piu' vecchia, alternando le telecamere a ogni giornata. Il cursore avanza solo sulla
                    # parte iniziale continua di finestre riuscite: le giornate recenti gia' scaricate non
                    # si riscaricano (registro files), e nel ciclo dopo si riprende l'arretrato rimasto.
                    plans=[]
                    for camera,row in rows.items():
                        if not self.sd_selected(camera):continue
                        if not row['enabled'] or not row['host'] or not row['password'] or row.get('provider','hikvision')!='hikvision':continue
                        window_start=self.ordinary_start(db,camera,datetime.now(sd.UTC))
                        now=datetime.now(sd.UTC)-timedelta(minutes=2)
                        cursor='cursor:'+camera
                        previous=db.execute('SELECT value FROM meta WHERE key=?',(cursor,)).fetchone()
                        after=max(window_start,sd.instant(previous[0])-timedelta(minutes=10)) if previous else window_start
                        floor=now-timedelta(days=PERIODIC_MAX_BACKLOG_DAYS)
                        if after<floor:
                            LOG.warning('archive_backlog_skipped camera=%s start=%s end=%s',camera,sd.stamp(after),sd.stamp(floor))
                            after=floor
                        windows=[]
                        while after<now:
                            until=min(now,after+timedelta(days=1));windows.append((after,until));after=until
                        if windows:plans.append(dict(camera=camera,row=row,cursor=cursor,windows=windows,done=set(),next=0,alive=True))
                    for rank in range(max((len(plan['windows']) for plan in plans),default=0)):
                        if self.stop.is_set() or self.cancel.is_set() or not self.config['enabled']:break
                        for plan in plans:
                            if self.stop.is_set() or self.cancel.is_set() or not self.config['enabled']:break
                            index=len(plan['windows'])-1-rank
                            if not plan['alive'] or index<0:continue
                            if not self.sd_selected(plan['camera']):plan['alive']=False;continue
                            self.state['camera']=plan['row']['label'];after,until=plan['windows'][index]
                            try:
                                outcome=process(plan['camera'],plan['row'],after,until,plan['cursor'])
                            except (sd.RecordingError,ArchiveError,OSError,ValueError) as error:
                                if self.deployment_interruption(error):return interrupted()
                                camera_failed(plan['camera'],error);plan['alive']=False;continue
                            if outcome=='deploy':return interrupted()
                            if outcome=='stop':break
                            if outcome=='abort':plan['alive']=False;continue
                            if outcome=='ok':
                                plan['done'].add(index)
                                while plan['next'] in plan['done']:plan['next']+=1
                                if plan['next']:
                                    db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(plan['cursor'],sd.stamp(plan['windows'][plan['next']-1][1])));db.commit()
                    if not (self.stop.is_set() or self.cancel.is_set()):
                        db.execute("INSERT OR REPLACE INTO meta VALUES ('cycle_done',?)",(slot,));db.commit()
                self.make_room(db,root,limit)
            self.state['message']=('Archivio automatico disattivato' if not self.config['enabled'] else 'Copia completata' if not self.state['errors'] else 'Copia completata con telecamere da riprovare')
        except (OSError,ArchiveError,sqlite3.Error):self.state['message']='Archivio non disponibile: controllare cartella e spazio sul server.'
        finally:self.state['running']=False;self.state['camera']='';self.transfer.release()
        return True
    async def run(self):
        resume=True
        while not self.stop.is_set():
            try:
                slot=None if self.state.get('deployment_interrupted') else self.due_slot(datetime.now())
                if resume and not slot and not self.state.get('deployment_interrupted'):
                    resume=False;slot=self.resume_slot(datetime.now())
                    if slot:LOG.info('archive_cycle_resumed slot=%s',slot)
                if slot:await asyncio.to_thread(self.cycle,slot,on_file=getattr(self,'on_periodic_sd_file',None),deferred_on_file=True,new_files_only=True)
            except (OSError,ValueError,sqlite3.Error):self.state['message']='Archivio non disponibile: verificare la configurazione.'
            await asyncio.sleep(15)
    def close(self):self.stop.set();self.cancel.set()
