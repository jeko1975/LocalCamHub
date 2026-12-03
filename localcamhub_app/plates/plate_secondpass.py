# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private second-pass bookkeeping. No worker, scheduling, API route or SD access."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone
from pathlib import Path
import hashlib,json,math,re

LEGACY='historical-legacy-v1'
DETAIL='historical-detail-v1'
PROFILES={LEGACY,DETAIL}
BUSY={'queued','running','waiting','interrupted','paused','restoring','preparing','stopping'}
FINISHED={'idle','completed','completed_with_errors','cancelled','error'}

def instant(value):
    parsed=datetime.fromisoformat(value.replace('Z','+00:00')) if isinstance(value,str) else value
    if not isinstance(parsed,datetime) or parsed.tzinfo is None:raise ValueError('Timestamp UTC richiesto.')
    return parsed.astimezone(timezone.utc)

def file_id(value):
    if not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value):raise ValueError('Identita video non valida.')
    return value

@dataclass(frozen=True)
class AnalysisSpec:
    channel:str
    profile:str
    interval:int
    confidence:float
    confirmations:int
    roi:tuple
    # Fingerprint of worker models, worker.json and frame pipeline (64 hex), from
    # the running worker. '' = old worker on the old pipeline: hashes unchanged.
    engine:str=''
    def __post_init__(self):
        if not isinstance(self.engine,str) or self.engine and not re.fullmatch('[a-f0-9]{64}',self.engine):raise ValueError('Motore analisi non valido.')
        if not isinstance(self.channel,str) or not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,80}-\d{1,2}',self.channel) or not isinstance(self.profile,str) or self.profile not in PROFILES:raise ValueError('Profilo analisi non valido.')
        if type(self.interval) is not int or not 1<=self.interval<=10 or type(self.confirmations) is not int or not 1<=self.confirmations<=5:raise ValueError('Intervalli analisi non validi.')
        if type(self.confidence) not in (int,float) or not math.isfinite(self.confidence) or not .5<=self.confidence<=.99:raise ValueError('Affidabilita non valida.')
        if type(self.roi) is not tuple or len(self.roi)!=4 or any(type(n) not in (int,float) or not math.isfinite(n) for n in self.roi) or not 0<=self.roi[0]<self.roi[2]<=1 or not 0<=self.roi[1]<self.roi[3]<=1:raise ValueError('Zona di analisi non valida.')
    @property
    def parameters_hash(self):
        # Bump profile when inference/confirmation semantics change. Models,
        # worker.json and the frame pipeline enter through `engine`, so a video
        # analysed by another engine is no longer "completed" for this one.
        payload={'schema':1,'profile':self.profile,'channel':self.channel,'interval':self.interval,'confidence':float(self.confidence),'confirmations':self.confirmations,'roi':[float(n) for n in self.roi],'confirmation_policy':'observe15-dedup60-v1'}
        if self.engine:payload['engine']=self.engine
        return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    @property
    def pass_token(self):return self.profile+':'+self.parameters_hash
    @classmethod
    def from_config(cls,channel,config,*,requested_profile,capabilities,detail_enabled=True,engine=''):
        if not isinstance(requested_profile,str) or requested_profile not in PROFILES:raise ValueError('Versione analisi non prevista.')
        if type(detail_enabled) is not bool or not isinstance(capabilities,dict):raise ValueError('Capacita worker non valide.')
        if not isinstance(config,dict) or not isinstance(config.get('cameras'),dict) or not isinstance(config['cameras'].get(channel),dict):raise ValueError('Configurazione analisi non valida.')
        row=config['cameras'][channel]
        if row.get('enabled') is not True:raise ValueError('Canale analisi disattivato.')
        actual=DETAIL if requested_profile==DETAIL and detail_enabled and capabilities.get('_historical_detail') is True else LEGACY
        roi=row.get('roi',[0,0,1,1])
        if not isinstance(roi,(list,tuple)) or not all(key in config for key in ('interval','confidence','confirmations')):raise ValueError('Configurazione analisi incompleta.')
        return cls(channel,actual,config['interval'],config['confidence'],config['confirmations'],tuple(roi),engine)

def valid_pass_token(value):
    return isinstance(value,str) and any(re.fullmatch(re.escape(profile)+':[a-f0-9]{64}',value) for profile in PROFILES)

def validate_pass_config(token,channel,config,engine=''):
    if not valid_pass_token(token):raise ValueError('Versione ripasso non valida.')
    profile=token.split(':',1)[0]
    expected=AnalysisSpec.from_config(channel,config,requested_profile=profile,capabilities={'_historical_detail':True},engine=engine)
    if expected.pass_token!=token:raise ValueError('Parametri ripasso cambiati.')

def migrate(db):
    """Explicit migration on a backed-up writable DB; never called by selector."""
    db.execute('CREATE TABLE IF NOT EXISTS plate_replay_versions (id TEXT NOT NULL,channel TEXT NOT NULL,profile TEXT NOT NULL,parameters_hash TEXT NOT NULL,completed_at TEXT NOT NULL,PRIMARY KEY(id,channel,profile,parameters_hash))')

def has_table(db,name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())

def completed(db,ident,spec):
    file_id(ident)
    if not isinstance(spec,AnalysisSpec):raise ValueError('Specifica analisi richiesta.')
    return has_table(db,'plate_replay_versions') and bool(db.execute('SELECT 1 FROM plate_replay_versions WHERE id=? AND channel=? AND profile=? AND parameters_hash=?',(ident,spec.channel,spec.profile,spec.parameters_hash)).fetchone())

def outdated(db,ident,spec):
    """Certified only under another engine (models, worker.json or frame pipeline):
    due for a new analysis. Unversioned (legacy or partial) videos and old workers
    without an engine fingerprint keep the permanent skip of plate_replay_files."""
    file_id(ident)
    if not isinstance(spec,AnalysisSpec):raise ValueError('Specifica analisi richiesta.')
    if not spec.engine or not has_table(db,'plate_replay_versions'):return False
    rows=set(db.execute('SELECT profile,parameters_hash FROM plate_replay_versions WHERE id=? AND channel=?',(ident,spec.channel)).fetchall())
    return bool(rows) and (spec.profile,spec.parameters_hash) not in rows

def mark_completed(db,ident,spec,*,reached_eof,cancelled,error_count,capabilities,detail_executed,completed_at):
    """Caller owns transaction and proves actual EOF/mode, never just await-return."""
    file_id(ident)
    if not isinstance(spec,AnalysisSpec) or type(reached_eof) is not bool or type(cancelled) is not bool or type(error_count) is not int or error_count<0 or type(detail_executed) is not bool or not isinstance(capabilities,dict):raise ValueError('Esito analisi non valido.')
    when=instant(completed_at).isoformat(timespec='seconds')
    if not reached_eof or cancelled or error_count:return False
    actual_detail=detail_executed and capabilities.get('_historical_detail') is True
    if (spec.profile==DETAIL)!=actual_detail:return False
    if not db.in_transaction:raise ValueError('Transazione esplicita richiesta.')
    db.execute('INSERT OR IGNORE INTO plate_replay_versions VALUES (?,?,?,?,?)',(ident,spec.channel,spec.profile,spec.parameters_hash,when))
    # Legacy marker remains intact; a second pass neither resets nor increments a job.
    return True

@dataclass(frozen=True)
class Candidate:
    ident:str
    camera:str
    start:str
    end:str
    relative:str
    size:int
    spec:AnalysisSpec

def select_candidates(archive_db,plates_db,*,specs,single_lens_cameras,recovery_state,recovery_executing,worker_capabilities,now,retention_days,limit=1,cursor=None):
    """RO plan, not an activation; no migration and no cross-DB atomic snapshot."""
    if type(recovery_executing) is not bool or type(retention_days) is not int or not 1<=retention_days<=365 or type(limit) is not int or not 1<=limit<=100:raise ValueError('Limiti ripasso non validi.')
    if not isinstance(specs,dict) or not isinstance(single_lens_cameras,(set,frozenset)) or not isinstance(recovery_state,dict) or not isinstance(worker_capabilities,dict):raise ValueError('Selezione ripasso non valida.')
    for camera,spec in specs.items():
        if not isinstance(spec,AnalysisSpec) or spec.profile!=DETAIL or spec.channel[7:].rsplit('-',1)[0]!=camera:raise ValueError('Lente esplicita richiesta.')
    if cursor is not None and (type(cursor) is not tuple or len(cursor)!=3 or not isinstance(cursor[0],str) or not re.fullmatch('[a-z0-9_-]{1,80}',cursor[0]) or type(cursor[1]) not in (int,float) or not math.isfinite(cursor[1]) or not isinstance(cursor[2],str) or not re.fullmatch('[a-f0-9]{64}',cursor[2])):raise ValueError('Continuazione non valida.')
    result={'runnable':False,'reason':'','candidates':[],'cursor':None,'requires_lease_and_revalidation':True,'cross_database_snapshot_atomic':False,'legacy_markers_preserved':True}
    if recovery_executing or recovery_state.get('phase') in BUSY:result['reason']='recovery_active';return result
    if recovery_state.get('phase') not in FINISHED:result['reason']='recovery_not_complete';return result
    if worker_capabilities.get('_historical_detail') is not True:result['reason']='worker_unsupported';return result
    if not has_table(plates_db,'plate_replay_files'):result['reason']='no_completed_legacy_files';return result
    stop=instant(now);cutoff=stop-timedelta(days=retention_days)
    pending=has_table(plates_db,'plate_replay_pending')
    live=' AND NOT EXISTS(SELECT 1 FROM live_files l WHERE l.id=f.id)' if has_table(archive_db,'live_files') else ''
    continuation=' AND (f.camera,julianday(f.start),f.id)>(?,?,?)' if cursor is not None else ''
    rows=archive_db.execute("SELECT f.id,f.camera,f.start,f.end,f.path,f.size,julianday(f.start) FROM files f WHERE f.removed=0 AND (f.path LIKE '%.mp4' OR f.path LIKE '%.mkv') AND julianday(f.end)>=julianday(?) AND julianday(f.start)<=julianday(?)"+live+continuation+' ORDER BY f.camera,julianday(f.start),f.id LIMIT 1001',(cutoff.isoformat(),stop.isoformat(),*(cursor or ()))).fetchall()
    scanned=0
    last=None
    for ident,camera,start,end,relative,size,day in rows[:1000]:
        scanned+=1
        last=(camera,day,ident)
        spec=specs.get(camera)
        if spec is None or camera not in single_lens_cameras or (pending and plates_db.execute('SELECT 1 FROM plate_replay_pending WHERE id=?',(ident,)).fetchone()):continue
        if not plates_db.execute('SELECT 1 FROM plate_replay_files WHERE id=?',(ident,)).fetchone() or completed(plates_db,ident,spec):continue
        file_id(ident)
        if type(size) is not int or size<=0:continue
        result['candidates'].append(Candidate(ident,camera,start,end,relative,size,spec))
        if len(result['candidates'])>=limit:break
    more=len(rows)>scanned
    result.update(runnable=bool(result['candidates']),reason='ready' if result['candidates'] else 'no_candidates',scanned=scanned,more_possible=more,cursor=last if more else None)
    return result

@contextmanager
def leased_candidate(archive,candidate,*,expected_directory_hash,recovery_state,recovery_executing):
    """One file only. Future driver must additionally own the shared OCR exclusion."""
    if not isinstance(candidate,Candidate):raise ValueError('Candidato richiesto.')
    if recovery_executing is not False or recovery_state.get('phase') not in FINISHED:raise ValueError('Acquisizione storica non completata.')
    root=Path(archive.config['directory']).resolve();actual=hashlib.sha256(str(root).encode()).hexdigest()
    if actual!=expected_directory_hash:raise ValueError('Destinazione cambiata.')
    lease=None
    try:
        with archive.config_lock,archive.storage_lock:
            if Path(archive.config['directory']).resolve()!=root:raise ValueError('Destinazione cambiata.')
            lease=archive.acquire_read_lease(candidate.ident)
            with archive.database() as db:
                row=db.execute('SELECT camera,start,end,path,size,removed FROM files WHERE id=?',(candidate.ident,)).fetchone()
                live=has_table(db,'live_files') and db.execute('SELECT 1 FROM live_files WHERE id=?',(candidate.ident,)).fetchone()
            if row!=(candidate.camera,candidate.start,candidate.end,candidate.relative,candidate.size,0) or live:raise ValueError('Inventario video cambiato.')
            path=archive.owned_path(root,candidate.relative)
            if not path.is_file() or path.stat().st_size!=candidate.size:raise ValueError('Video non disponibile.')
        yield path
    finally:
        if lease is not None:archive.release_read_lease(lease)

def find_duplicate(db,*,origin,channel,text,stamp,cutoff):
    """Opt-in candidate-level match, symmetric strict <60s, inside write transaction."""
    if not db.in_transaction:raise ValueError('Transazione esplicita richiesta.')
    if not re.fullmatch('[a-f0-9]{64}',origin) or not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,80}-\d{1,2}',channel) or not re.fullmatch('[A-Z0-9]{5,12}',text):raise ValueError('Lettura non valida.')
    camera,lens=channel[7:].rsplit('-',1);when=instant(stamp);after=instant(cutoff)
    exact=db.execute("SELECT p.id,p.camera,p.plate,COALESCE(NULLIF(m.lens,''),'1'),p.time FROM plate_sources s JOIN plates p ON p.id=s.event LEFT JOIN plate_media m ON m.id=p.id WHERE s.source=?",(origin,)).fetchone()
    if exact:
        if exact[1:4]!=(camera,text,lens):raise ValueError('Provenienza lettura incoerente.')
        if instant(exact[4])>=after:return exact[0]
        # Reassign only the expiring source alias, never silently retain an expired event.
        db.execute('DELETE FROM plate_sources WHERE source=?',(origin,))
    # julianday narrows the query; Python UTC timedelta enforces exact 59/60/61 boundaries.
    rows=db.execute("SELECT p.id,p.time FROM plates p LEFT JOIN plate_media m ON m.id=p.id WHERE p.camera=? AND p.plate=? AND COALESCE(NULLIF(m.lens,''),'1')=? AND julianday(p.time)>=julianday(?) AND julianday(p.time)>=julianday(?) AND julianday(p.time)<=julianday(?)",(camera,text,lens,after.isoformat(),(when-timedelta(seconds=61)).isoformat(),(when+timedelta(seconds=61)).isoformat())).fetchall()
    matching=[(abs((instant(time)-when).total_seconds()),ident) for ident,time in rows if abs((instant(time)-when).total_seconds())<60 and instant(time)>=after]
    return min(matching)[1] if matching else None

# 02/12/2026: un'auto ferma davanti alla telecamera veniva salvata a ogni filmato SD, anche a
# minuti od ore di distanza (una targa reale: 212 letture in cinque giorni, anche di notte), perche'
# find_duplicate guarda solo 60 secondi. Stessa camera, lente e targa con il riquadro nello
# stesso punto (centro entro STAY_BOX dell'inquadratura su ciascun asse) e a non piu' di
# STAY_GAP dall'ultima volta che e' stata vista sono la stessa sosta: la lettura diventa un
# alias dell'evento gia' salvato. Calibrato sulle letture del 27/11-1/12: con 0,02 e 60 minuti
# le righe scendono da 356 a 97 e due passaggi distinti della stessa auto restano separati.
STAY_GAP=timedelta(minutes=60)
STAY_BOX=0.02

def _box_centre(value):
    box=json.loads(value) if isinstance(value,str) else value
    if not isinstance(box,list) or len(box)!=4 or any(type(v) not in (int,float) or not 0<=v<=1 for v in box):raise ValueError('Riquadro non valido.')
    return (box[0]+box[2])/2,(box[1]+box[3])/2

def find_stay(db,*,channel,text,stamp,box,cutoff):
    """Same parked car: same camera, lens and text, box centre within STAY_BOX and the reading
    within STAY_GAP of the stay's first/last sighting. Widens the stay and returns its event."""
    if not db.in_transaction:raise ValueError('Transazione esplicita richiesta.')
    if not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,80}-\d{1,2}',channel) or not re.fullmatch('[A-Z0-9]{5,12}',text):raise ValueError('Lettura non valida.')
    camera,lens=channel[7:].rsplit('-',1);when=instant(stamp);after=instant(cutoff);x,y=_box_centre(box)
    rows=db.execute("SELECT p.id,p.time,p.box,s.first,s.last FROM plates p LEFT JOIN plate_media m ON m.id=p.id LEFT JOIN plate_stays s ON s.event=p.id WHERE p.camera=? AND p.plate=? AND COALESCE(NULLIF(m.lens,''),'1')=? AND julianday(p.time)>=julianday(?) AND julianday(COALESCE(s.first,p.time))<=julianday(?) AND julianday(COALESCE(s.last,p.time))>=julianday(?)",(camera,text,lens,after.isoformat(),(when+STAY_GAP).isoformat(),(when-STAY_GAP).isoformat())).fetchall()
    best=None
    for ident,time,raw,first,last in rows:
        try:cx,cy=_box_centre(raw)
        except (ValueError,TypeError):continue
        if abs(cx-x)>STAY_BOX or abs(cy-y)>STAY_BOX:continue
        first,last=instant(first or time),instant(last or time)
        if not first-STAY_GAP<=when<=last+STAY_GAP:continue
        distance=0 if first<=when<=last else min(abs((when-first).total_seconds()),abs((when-last).total_seconds()))
        if best is None or (distance,ident)<best[:2]:best=(distance,ident,first,last)
    if best is None:return None
    _,ident,first,last=best
    db.execute('INSERT OR REPLACE INTO plate_stays VALUES (?,?,?)',(ident,min(first,when).isoformat(),max(last,when).isoformat()))
    return ident

def bind_source(db,origin,event):
    if not db.in_transaction:raise ValueError('Transazione esplicita richiesta.')
    current=db.execute('SELECT event FROM plate_sources WHERE source=?',(origin,)).fetchone()
    if current and current[0]!=event:raise ValueError('Provenienza gia assegnata.')
    if not db.execute('SELECT 1 FROM plates WHERE id=?',(event,)).fetchone():raise ValueError('Lettura non disponibile.')
    db.execute('INSERT OR IGNORE INTO plate_sources VALUES (?,?)',(origin,event))
