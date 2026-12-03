# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private file-operator cleanup of catalogued continuous MP4 recordings only.

No HTTP action, caller path, camera access, history backup or SD job mutation.
The durable queue and tombstones precede deletion, including on locked files.
"""
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading

LOG=logging.getLogger('video_server.archive_maintenance')
ACTION='purge_continuous_mp4'
BATCH=32
POLL_SECONDS=5


class Maintenance:
    def __init__(self,archive,base,protect=lambda path:None):
        self.archive=archive;self.base=Path(base);self.protect=protect
        self.lock=threading.RLock()
        self.status_path=self.base/'archive_maintenance_status.json'
        self.pending=True

    @staticmethod
    def migrate(db):
        db.execute('CREATE TABLE IF NOT EXISTS continuous_mp4_purges (id TEXT PRIMARY KEY,root_hash TEXT NOT NULL,selected INTEGER NOT NULL,rejected INTEGER NOT NULL)')
        db.execute("CREATE TABLE IF NOT EXISTS continuous_mp4_purge_files (id TEXT PRIMARY KEY,job TEXT NOT NULL,path TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',error_class TEXT NOT NULL DEFAULT '',attempts INTEGER NOT NULL DEFAULT 0)")

    def root(self):
        chosen=Path(self.archive.config['directory'])
        if not self.archive.config['directory'] or not chosen.is_dir():raise ValueError('ArchiveUnavailable')
        if chosen.is_symlink() or chosen.is_junction() or any(p.is_symlink() or p.is_junction() for p in chosen.parents):raise ValueError('UnsafeArchiveRoot')
        return chosen.resolve()

    @staticmethod
    def root_hash(root):return hashlib.sha256(str(root).encode('utf-8')).hexdigest()

    def path(self,root,ident,relative,camera=None):
        match=re.fullmatch(r'([a-z0-9_-]+)/\d{8}/([a-f0-9]{64})\.mp4',relative or '')
        if not match or match[2]!=ident or (camera is not None and match[1]!=camera):raise ValueError('InvalidCatalogPath')
        path=self.archive.owned_path(root,relative)
        if path.suffix!='.mp4' or path.name!=ident+'.mp4' or not path.resolve().is_relative_to(root):raise ValueError('InvalidCatalogPath')
        # owned_path checks the file and both known levels; retain an independent
        # complete-parent guard so a future archive path change cannot loosen it.
        if path.is_symlink() or path.is_junction() or any(p.is_symlink() or p.is_junction() for p in path.parents):raise ValueError('UnsafeCatalogPath')
        if path.exists() and not path.is_file():raise ValueError('InvalidCatalogType')
        return path

    def start(self,ident):
        if not isinstance(ident,str) or not re.fullmatch('[a-f0-9]{32}',ident):raise ValueError('InvalidOperatorId')
        if self.archive is None:raise ValueError('ArchiveUnavailable')
        with self.archive.config_lock,self.archive.storage_lock:
            if self.archive.config.get('live_format')!='mkv':raise ValueError('OriginalFormatRequired')
            root=self.root()
            with self.archive.database() as db:
                self.migrate(db);db.commit();db.execute('PRAGMA synchronous=FULL');db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM continuous_mp4_purges WHERE id=?',(ident,)).fetchone():return
                candidates=[];rejected=0
                # This snapshot intentionally excludes in-progress partial files.
                rows=db.execute("SELECT f.id,f.path,f.camera FROM files f JOIN live_files l ON l.id=f.id WHERE f.removed=0 AND l.format='mp4' AND f.path LIKE '%.mp4' AND NOT EXISTS(SELECT 1 FROM periodic_sd_files s WHERE s.id=f.id)")
                for file_id,relative,camera in rows:
                    try:self.path(root,file_id,relative,camera)
                    except (OSError,ValueError):rejected+=1;continue
                    candidates.append((file_id,ident,relative))
                db.execute('INSERT INTO continuous_mp4_purges VALUES (?,?,?,?)',(ident,self.root_hash(root),len(candidates),rejected))
                db.executemany('INSERT OR IGNORE INTO continuous_mp4_purge_files (id,job,path) VALUES (?,?,?)',candidates)
                # Active live OCR sees removed=1 and revokes its old lease. Do not
                # remove that lease here: unlink waits for the actual reader exit.
                db.executemany('UPDATE files SET removed=1 WHERE id=?',((row[0],) for row in candidates))
            LOG.info('continuous_mp4_purge_queued selected=%d rejected=%d',len(candidates),rejected)
            self.pending=True

    def sweep(self):
        if self.archive is None:return {}
        with self.archive.config_lock,self.archive.storage_lock:
            root=self.root();fingerprint=self.root_hash(root)
            with self.archive.database() as db:
                self.migrate(db);db.commit()
                rows=db.execute("SELECT q.id,q.path FROM continuous_mp4_purge_files q JOIN continuous_mp4_purges j ON j.id=q.job WHERE q.state='pending' AND j.root_hash=? ORDER BY q.attempts,q.rowid LIMIT ?",(fingerprint,BATCH)).fetchall()
                for ident,relative in rows:
                    if ident in self.archive.readers or ident in self.archive.read_leases.values():
                        db.execute("UPDATE continuous_mp4_purge_files SET attempts=attempts+1,error_class='InUse' WHERE id=?",(ident,));continue
                    # Recheck provenance and immutable catalog path after intent;
                    # a reused/modified row must never authorize another file.
                    row=db.execute("SELECT f.path,f.camera,f.removed,l.format FROM files f JOIN live_files l ON l.id=f.id WHERE f.id=? AND NOT EXISTS(SELECT 1 FROM periodic_sd_files s WHERE s.id=f.id)",(ident,)).fetchone()
                    if not row or row[0]!=relative or row[2]!=1 or row[3]!='mp4':
                        db.execute("UPDATE continuous_mp4_purge_files SET state='blocked',error_class='CatalogChanged' WHERE id=?",(ident,));continue
                    try:
                        path=self.path(root,ident,relative,row[1])
                        path.unlink(missing_ok=True)
                    except (OSError,ValueError) as error:
                        db.execute('UPDATE continuous_mp4_purge_files SET attempts=attempts+1,error_class=? WHERE id=?',(type(error).__name__,ident));continue
                    db.execute("UPDATE continuous_mp4_purge_files SET state='deleted',error_class='',attempts=attempts+1 WHERE id=?",(ident,))
                    db.execute('UPDATE files SET size=0 WHERE id=? AND removed=1',(ident,))
                db.commit()
                jobs=db.execute('SELECT COUNT(*),COALESCE(SUM(selected),0),COALESCE(SUM(rejected),0) FROM continuous_mp4_purges').fetchone()
                counts=dict(db.execute('SELECT state,COUNT(*) FROM continuous_mp4_purge_files GROUP BY state'))
                errors=dict(db.execute("SELECT error_class,COUNT(*) FROM continuous_mp4_purge_files WHERE state<>'deleted' AND error_class<>'' GROUP BY error_class"))
                return {'schema':1,'action':ACTION,'jobs':jobs[0],'selected':jobs[1],'rejected':jobs[2],
                        'deleted':counts.get('deleted',0),'pending':counts.get('pending',0),'blocked':counts.get('blocked',0),'error_classes':errors}

    def publish(self,value):
        if not value:return
        temp=self.status_path.with_suffix('.json.tmp')
        if temp.is_symlink() or temp.is_junction() or self.status_path.is_symlink() or self.status_path.is_junction():raise ValueError('UnsafeStatusFile')
        temp.touch(exist_ok=True);self.protect(temp)
        temp.write_text(json.dumps(value,sort_keys=True),encoding='utf-8');temp.replace(self.status_path)

    def consume_request(self,request):
        """Intercept ONLY our action; all original replay actions remain untouched."""
        if not request.exists():return False
        if request.is_symlink() or request.is_junction() or request.stat().st_size>4096:return False
        value=json.loads(request.read_text(encoding='utf-8-sig'))
        if not isinstance(value,dict) or value.get('action')!=ACTION:return False
        self.protect(request)
        try:
            if set(value)!={'schema','action','id'} or type(value['schema']) is not int or value['schema']!=1:raise ValueError('InvalidOperatorRequest')
            self.start(value['id'])
        except ValueError as error:
            self.publish({'schema':1,'action':ACTION,'status':'rejected','error_class':type(error).__name__})
        # Database/IO failures retain the operator request for a later retry.
        request.unlink()
        return True

    @staticmethod
    def is_request(request):
        if not request.exists() or request.is_symlink() or request.is_junction() or request.stat().st_size>4096:return False
        value=json.loads(request.read_text(encoding='utf-8-sig'))
        return isinstance(value,dict) and value.get('action')==ACTION

    def poll(self,request):
        with self.lock:
            try:
                requested=self.consume_request(request)
                # One startup sweep restores durable pending intents. Thereafter
                # idle polling only peeks at the private request file, without DB
                # migrations/queries or competing with acquisition and OCR.
                if self.pending or requested:
                    status=self.sweep();self.pending=bool(status.get('pending'))
                    if status.get('jobs'):self.publish(status)
            except (OSError,ValueError,sqlite3.Error) as error:
                LOG.warning('continuous_mp4_maintenance_failed error_class=%s',type(error).__name__)

    async def watch(self,request,stopped):
        import asyncio
        while not stopped():
            work=asyncio.create_task(asyncio.to_thread(self.poll,request))
            try:await asyncio.shield(work)
            except asyncio.CancelledError:
                await work;raise
            await asyncio.sleep(POLL_SECONDS)
