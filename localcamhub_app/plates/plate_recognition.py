# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Analisi targhe opzionale per canale, locale e separata dal motore video."""
import asyncio
from bisect import bisect_right
from contextlib import contextmanager,nullcontext
import base64
from datetime import datetime,timezone,timedelta
import json
import hashlib
import logging
import math
import threading
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid
from localcamhub_app.cameras import ip_cameras
from localcamhub_app.plates import plate_backfill
from localcamhub_app.plates import plate_secondpass
from localcamhub_app.plates.plate_history import PlateHistory,Changed,Denied
from localcamhub_app.plates.plate_live_postprocess import LivePostprocess
from localcamhub_app.cameras.stream_recordings import stop_process,input_url
from localcamhub_app.server.video_engine import KillJob

LOG=logging.getLogger('localcamhub.plates')

DEFAULT={'cameras':{},'interval':1,'confidence':.8,'confirmations':2,'retention_days':7,'plate_format':'international','decision':'auto','format_decode':False}
# exact: identical text on distinct frames, each above the threshold (legacy).
# consensus: per-position vote over the frames of one vehicle track.
# auto (default): consensus for readings scored on the OCR (worker with
# ocr_confidence/char_probs), exact for an older worker, whose behaviour is
# therefore unchanged. Measured on real clips in docs/PLATE_EVAL.md: with OCR
# scores, exact also saves one-character variants of parked plates; the track
# vote never yields a second plate for the same vehicle.
DECISIONS=('auto','exact','consensus')
IT_LETTERS='ABCDEFGHJKLMNPRSTVWXYZ'
PLATE_FORMATS={
    'international':re.compile(r'[A-Z0-9]{5,12}'),
    # Only ordinary modern Italian car plates. Other vehicle/foreign/historic
    # formats require the explicitly selectable international policy.
    'it_standard':re.compile(r'['+IT_LETTERS+r']{2}[0-9]{3}['+IT_LETTERS+r']{2}'),
}
IT_SLOTS=tuple(IT_LETTERS if index in (0,1,5,6) else '0123456789' for index in range(7))
# A track groups readings of one vehicle: same channel (camera+lens), same text
# length, gap below the 15 s observation window, nearby box, few differing
# characters. Both bounds keep memory finite on busy or parked scenes.
CONSENSUS_WINDOW=15
CONSENSUS_MAX_TRACKS=32
CONSENSUS_MAX_FRAMES=12
CONSENSUS_MAX_DISTANCE=.3


def plate_matches_format(text,plate_format):
    pattern=PLATE_FORMATS.get(plate_format) if type(plate_format) is str else None
    return isinstance(text,str) and pattern is not None and pattern.fullmatch(text) is not None


def _probability(value):
    return type(value) in (int,float) and math.isfinite(value) and 0<=value<=1


# Readings that carry `ocr_confidence` and `char_probs` (worker since 2026-11)
# are scored on the OCR alone. The detector confidence says "this is a plate",
# not "the text is right": on these small 4K-reduced plates it stays at 0.3-0.7
# and, through min(detector, OCR), blocked every reading. The worker already
# filters detections at its own threshold (0.45). The mean OCR confidence is
# compared with `confidence`; the weakest character must also reach
# MIN_CHAR_PROB, because a mean over 9-10 slots (padding included) hides one
# uncertain character. Calibrated on real clips: docs/PLATE_EVAL.md.
MIN_CHAR_PROB=.9


def reading_score(item,text):
    """(score, weakest character or None) of one worker reading.

    Without both OCR fields (older worker) the score is the legacy `confidence`
    and the weakest character is None: behaviour unchanged."""
    ocr=item.get('ocr_confidence');probabilities=item.get('char_probs')
    if _probability(ocr) and isinstance(text,str) and isinstance(probabilities,list) and probabilities and len(probabilities)==len(text) and all(_probability(value) for value in probabilities):
        return float(ocr),float(min(probabilities))
    return item.get('confidence'),None


def character_distributions(item,text,score):
    """Per-position probability mass of one reading.

    Newer workers may send `alternatives` (per position, the top pairs
    [character, probability] in decreasing order) and `char_probs` (probability
    of the chosen character). Older workers send neither: every character then
    inherits the frame score, i.e. min(mean OCR probability, detector).
    Returns (distributions, source, invalid_fields).
    """
    invalid=[];length=len(text)
    alternatives=item.get('alternatives')
    if alternatives is not None:
        result=[]
        if isinstance(alternatives,list) and len(alternatives)==length:
            for index,row in enumerate(alternatives):
                if not isinstance(row,list) or not 1<=len(row)<=5:break
                mass={};names=set();total=0.0;previous=1.0
                for pair in row:
                    if not isinstance(pair,list) or len(pair)!=2 or not isinstance(pair[0],str) or len(pair[0])!=1 or pair[0] in names or not _probability(pair[1]) or pair[1]>previous+1e-9:break
                    names.add(pair[0]);total+=pair[1];previous=pair[1]
                    # Padding or symbols stay outside the vote: their mass is residual.
                    if re.fullmatch('[A-Z0-9]',pair[0]):mass[pair[0]]=float(pair[1])
                else:
                    if total<=1.001 and row[0][0]==text[index]:
                        result.append(mass);continue
                break
        if len(result)==length:return result,'alternatives',invalid
        invalid.append('alternatives')
    probabilities=item.get('char_probs')
    if probabilities is not None:
        if isinstance(probabilities,list) and len(probabilities)==length and all(_probability(value) for value in probabilities):
            return [{character:float(value)} for character,value in zip(text,probabilities)],'char_probs',invalid
        invalid.append('char_probs')
    return [{character:float(score)} for character in text],'score',invalid


def consensus(frames):
    """Vote per position over [(distributions, text), ...] of one track.

    Each frame weighs the same; a position's mass is the mean probability that
    frame assigned to each character. The text takes the heaviest character per
    position and its confidence is the weakest position after the vote, so a
    single uncertain character is never hidden by a mean over the whole plate.
    """
    count=len(frames);masses=[];text=''
    for index in range(len(frames[0][0])):
        mass={}
        for distributions,_ in frames:
            for character,value in distributions[index].items():mass[character]=mass.get(character,0.0)+value
        mass={character:value/count for character,value in mass.items()}
        votes={character:sum(1 for _,seen in frames if seen[index]==character) for character in mass}
        text+=max(mass,key=lambda character:(round(mass[character],9),votes[character],-ord(character)))
        masses.append(mass)
    confidence=min(masses[index][character] for index,character in enumerate(text))
    return text,round(confidence,6),masses


def decode_it_standard(masses):
    """Most probable AA999AA combination from the voted per-position masses.

    Positions are independent, so the best combination is the best allowed
    character per position. Its confidence is conditioned on the format: mass
    of the chosen character over the allowed listed mass plus the unlisted
    residual (assumed allowed, which is the conservative side). Returns None
    when a position has no allowed candidate at all.
    """
    if len(masses)!=7:return None
    text='';confidence=1.0
    for allowed,mass in zip(IT_SLOTS,masses):
        candidates={character:value for character,value in mass.items() if character in allowed and value>0}
        if not candidates:return None
        residual=max(0.0,1-min(1.0,sum(mass.values())))
        best=max(candidates,key=lambda character:(round(candidates[character],9),-ord(character)))
        confidence=min(confidence,candidates[best]/min(1.0,sum(candidates.values())+residual))
        text+=best
    return text,round(confidence,6)


def _centre(box):return (box[0]+box[2])/2,(box[1]+box[3])/2


def _compatible(track,text,box):
    if track['length']!=len(text):return None
    differences=sum(1 for a,b in zip(track['text'],text) if a!=b)
    if differences>max(1,len(text)//3):return None
    (x1,y1),(x2,y2)=_centre(track['box']),_centre(box)
    distance=math.hypot(x1-x2,y1-y2)
    return None if distance>CONSENSUS_MAX_DISTANCE else (differences,distance)


def normalize(value):
    if not isinstance(value,dict) or set(value)-set(DEFAULT):raise ValueError('Impostazioni targhe non valide.')
    result={**DEFAULT,**value}
    for key,lo,hi in [('interval',1,10),('confirmations',1,5),('retention_days',1,365)]:
        if type(result[key]) is not int or not lo<=result[key]<=hi:raise ValueError('Valore fuori intervallo.')
    if type(result['confidence']) not in (int,float) or not .5<=result['confidence']<=.99:raise ValueError('Affidabilità non valida.')
    if type(result['plate_format']) is not str or result['plate_format'] not in PLATE_FORMATS:raise ValueError('Formato targhe non valido.')
    if type(result['decision']) is not str or result['decision'] not in DECISIONS:raise ValueError('Criterio di conferma non valido.')
    if type(result['format_decode']) is not bool:raise ValueError('Decodifica col formato non valida.')
    if not isinstance(result['cameras'],dict) or len(result['cameras'])>128:raise ValueError('Telecamere non valide.')
    cameras={}
    for name,row in result['cameras'].items():
        if not isinstance(name,str) or not re.fullmatch(r'cam-ip-[a-z0-9_-]{1,80}-\d{1,2}',name) or not isinstance(row,dict) or set(row)-{'enabled','roi','record_video','postprocess_motion','analyse_live'} or type(row.get('analyse_live',False)) is not bool or type(row.get('enabled')) is not bool or type(row.get('record_video',False)) is not bool or type(row.get('postprocess_motion',False)) is not bool:raise ValueError('Telecamera non valida.')
        roi=row.get('roi',[0,0,1,1])
        if not isinstance(roi,list) or len(roi)!=4 or any(type(v) not in (int,float) for v in roi) or not 0<=roi[0]<roi[2]<=1 or not 0<=roi[1]<roi[3]<=1:raise ValueError('Zona di lettura non valida.')
        cameras[name]={'enabled':row['enabled'],'analyse_live':row.get('analyse_live',False),'roi':roi,'record_video':row.get('record_video',False),'postprocess_motion':row.get('postprocess_motion',False)}
    result['cameras']=cameras
    return result


class Recognition:
    def __init__(self,base,rows,protect,archive=None,clock=None):
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.config_lock=threading.RLock();self.config_revision=0
        self.archive=archive;self.base=Path(base);self.rows=rows;self.protect=protect;self.path=self.base/'plate_recognition.json';self.db=self.base/'plate_events.sqlite3'
        self.config=normalize(json.loads(self.path.read_text(encoding='utf-8-sig'))) if self.path.exists() else normalize({})
        if self.path.exists():protect(self.path)
        if not self.db.exists():self.db.touch()
        protect(self.db)
        with self.database() as db:db.execute('CREATE TABLE IF NOT EXISTS plates (id TEXT PRIMARY KEY,camera TEXT,time TEXT,plate TEXT,confidence REAL,box TEXT)');db.execute('CREATE INDEX IF NOT EXISTS plate_camera_time ON plates(camera,time)')
        with self.database() as db:db.execute('CREATE TABLE IF NOT EXISTS plate_media (id TEXT PRIMARY KEY,image TEXT,lens TEXT)')
        if self.archive:self.archive.plate_recordings=self.recording_channels
        self.metrics={};self.frame_times={};self.diag_lock=threading.RLock();self.last_report=0;self.last_error={};self.backfill=None
        with self.database() as db:db.execute('CREATE TABLE IF NOT EXISTS plate_sources (source TEXT PRIMARY KEY,event TEXT)')
        # Prima e ultima volta che un'auto ferma e' stata vista (plate_secondpass.find_stay).
        with self.database() as db:db.execute('CREATE TABLE IF NOT EXISTS plate_stays (event TEXT PRIMARY KEY,first TEXT NOT NULL,last TEXT NOT NULL)')
        with self.database() as db:db.execute('CREATE TABLE IF NOT EXISTS plate_recording_sources (event TEXT NOT NULL,file_id TEXT NOT NULL,time TEXT NOT NULL,PRIMARY KEY(event,file_id))')
        # Readings accepted only through the opt-in format decoding: the voted OCR
        # text before decoding stays visible next to the saved one.
        with self.database() as db:db.execute('CREATE TABLE IF NOT EXISTS plate_decodings (id TEXT PRIMARY KEY,ocr_text TEXT NOT NULL,ocr_confidence REAL NOT NULL,policy TEXT NOT NULL)')
        self.worker_capabilities={}
        self.tasks={};self.latest={};self.observed={};self.saved={};self.consensus={};self.process=None;self.job=KillJob();self.state={'message':'Riconoscimento targhe disattivato','analysed':0,'detections':0};self.changed=asyncio.Event();self.history_admin=PlateHistory(self);self.startup_lock=asyncio.Lock();self.startup_at=None
    def count(self,kind,camera='',amount=1):
        with self.diag_lock:
            key=kind+(':'+camera if camera else '');self.metrics[key]=self.metrics.get(key,0)+amount
    def report(self,force=False,event='summary',camera='',error=''):
        now=time.monotonic()
        with self.diag_lock:
            if not force and now-self.last_report<30:return
            self.last_report=now
            payload={'updated_at':datetime.now(timezone.utc).isoformat(),'event':event,'camera':camera,'error_class':error,'status':dict(self.state),'postprocess':self.live_postprocess.public() if getattr(self,'live_postprocess',None) else None,'metrics':dict(self.metrics),'frame_times':dict(self.frame_times),'settings':{key:self.config.get(key,DEFAULT[key]) for key in ('interval','confidence','confirmations','plate_format','decision','format_decode')}}
            LOG.info('plate_diagnostic %s',json.dumps(payload,sort_keys=True))
            path=self.base/'plate_diagnostics.json';temp=path.with_name(path.name+'.tmp')
            try:
                temp.touch(exist_ok=True);self.protect(temp);temp.write_text(json.dumps(payload),encoding='utf-8');temp.replace(path)
            except OSError as failure:LOG.warning('plate_diagnostic_write error_class=%s',type(failure).__name__)
    def failure(self,stage,camera,error):
        self.count(stage+'_errors',camera);key=(stage,camera,type(error).__name__);now=time.monotonic()
        if now-self.last_error.get(key,-60)>=30:
            self.last_error[key]=now;LOG.warning('plate_failure stage=%s camera=%s error_class=%s',stage,camera,type(error).__name__);self.report(True,stage+'_error',camera,type(error).__name__)
    @contextmanager
    def database(self):
        db=sqlite3.connect(self.db,timeout=10)
        try:
            with db:yield db
        finally:db.close()
    def save(self,value):
        config=normalize(value);channels=ip_cameras.channels(self.rows())
        if any(name not in channels for name,c in config['cameras'].items() if c['enabled']):raise ValueError('Canale non disponibile.')
        with self.config_lock, self.archive.config_lock if self.archive else nullcontext():
            # An older client omitting the new field must not disable the active
            # format policy. Read the current value while holding the same lock.
            for key in ('plate_format','decision','format_decode'):
                if key not in value:config[key]=self.config.get(key,DEFAULT[key])
            if any(c['enabled'] and c['record_video'] for c in config['cameras'].values()):
                if self.archive is None:raise ValueError('Archivio non disponibile.')
                with self.archive.config_lock:
                    if not self.archive.config['directory']:self.archive.save({'directory':str((self.base/'recordings').resolve())})
                    self.archive.prepare_directory(self.archive.config)
            temp=self.path.with_name(self.path.name+'.'+uuid.uuid4().hex+'.tmp')
            try:temp.touch(exist_ok=False);self.protect(temp);temp.write_text(json.dumps(config),encoding='utf8');temp.replace(self.path)
            finally:temp.unlink(missing_ok=True)
            if config!=self.config:self.config_revision+=1
            self.config=config
    def postprocess_channels(self):
        return tuple(name for name,c in self.config['cameras'].items() if c['enabled'] and c.get('postprocess_motion',False))
    def sd_postprocess_channels(self):
        if self.archive is None or not hasattr(self.archive,'sd_selected'):return ()
        channels=ip_cameras.channels(self.rows())
        return tuple(name for name,c in self.config['cameras'].items() if c['enabled'] and name in channels and channels[name]['row'].get('provider','hikvision')=='hikvision' and self.archive.sd_selected(name[7:].rsplit('-',1)[0]))
    def recording_channels(self):
        return tuple(name for name,c in self.config['cameras'].items() if c['enabled'] and c['record_video'])
    def desired(self):
        return {name:channel for name,channel in ip_cameras.channels(self.rows()).items() if self.config['cameras'].get(name,{}).get('enabled') and self.config['cameras'][name].get('analyse_live',False) and ip_cameras.connectable(channel)}
    async def capture(self,name,channel,native=False):
        # native: the worker declared `image_hr`; FFmpeg keeps the camera
        # resolution and run() reduces each frame to 1920 px for detector/images.
        binary=self.base/'ffmpeg.exe'
        scale='' if native else r',scale=w=min(1920\,iw):h=-2';limit=plate_backfill.NATIVE_FRAME_LIMIT if native else plate_backfill.REDUCED_FRAME_LIMIT
        while True:
            process=None
            try:
                args=[str(binary),'-nostdin','-hide_banner','-loglevel','error','-rtsp_transport','tcp','-timeout','8000000','-i',input_url(self.archive,name,channel),'-map','0:v:0','-an','-vf',r'fps=1/'+str(self.config['interval'])+scale,'-threads','1','-c:v','mjpeg','-q:v','3','-f','image2pipe','pipe:1']
                process=await asyncio.create_subprocess_exec(*args,stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                self.job.assign(process.pid);buffer=b''
                while True:
                    block=await asyncio.wait_for(process.stdout.read(65536),15)
                    if not block:raise ValueError('Flusso interrotto.')
                    buffer+=block
                    if len(buffer)>limit:raise ValueError('Fotogramma oltre limite.')
                    while b'\xff\xd9' in buffer:
                        end=buffer.index(b'\xff\xd9')+2;image,buffer=buffer[:end],buffer[end:]
                        if image.startswith(b'\xff\xd8'):
                            stamp=datetime.now(timezone.utc).isoformat(timespec='seconds');self.latest[name]=(image,stamp,native);self.count('captured',name);self.frame_times[name]=stamp
            except (OSError,ValueError,asyncio.TimeoutError) as error:
                self.failure('capture',name,error)
                self.state['message']='Un flusso non è disponibile: nuovo tentativo tra 10 secondi.'
                await stop_process(process);process=None;await asyncio.sleep(10)
            finally:await stop_process(process)
    async def start_worker(self):
        binary=self.base/'plate-worker'/'plate_worker.exe';models=self.base/'plate-models'
        if not binary.is_file():raise ValueError('Motore targhe non installato sul server.')
        self.worker_capabilities={}
        self.process=await asyncio.create_subprocess_exec(str(binary),'--models',str(models),limit=plate_backfill.WORKER_LINE_LIMIT,stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.job.assign(self.process.pid)
        ready=json.loads(await asyncio.wait_for(self.process.stdout.readline(),30))
        if not ready.get('ready'):raise ValueError('Modelli targhe non pronti.')
        self.worker_capabilities=plate_backfill.worker_capabilities(ready)
        self.report(True,'worker_ready')
    def record(self,name,items,stamp=None,history=None,frame=None):
        with self.config_lock:
            if history is not None and history.get('live_postprocess'):
                if history.get('live_config_revision')!=self.config_revision or name not in self.postprocess_channels() or not plate_secondpass.valid_pass_token(history.get('analysis_pass')):raise ValueError('Analisi registrazioni revocata o modificata.')
            if history is not None and history.get('sd_postprocess'):
                if self.archive is None:raise ValueError('Archivio non disponibile.')
                with self.archive.config_lock:
                    if history.get('live_config_revision')!=self.config_revision or history.get('sd_config_revision')!=self.archive.sd_revision or name not in self.sd_postprocess_channels() or not plate_secondpass.valid_pass_token(history.get('analysis_pass')):raise ValueError('Analisi SD revocata o modificata.')
                    return self._record(name,items,stamp,history,frame)
            return self._record(name,items,stamp,history,frame)
    @staticmethod
    def bind_recording_source(db,event,source,name,text,source_time):
        if not isinstance(source,str) or not re.fullmatch('[a-f0-9]{64}',source):return False
        camera,lens=name[7:].rsplit('-',1)
        row=db.execute("SELECT p.camera,p.plate,COALESCE(NULLIF(m.lens,''),'1') FROM plates p LEFT JOIN plate_media m ON m.id=p.id WHERE p.id=?",(event,)).fetchone()
        if row is None:return False
        if row!=(camera,text,lens):raise ValueError('Provenienza registrazione incoerente.')
        stamp=datetime.fromtimestamp(source_time,timezone.utc).isoformat(timespec='seconds')
        db.execute('INSERT INTO plate_recording_sources (event,file_id,time) VALUES (?,?,?) ON CONFLICT(event,file_id) DO UPDATE SET time=CASE WHEN julianday(excluded.time)>julianday(plate_recording_sources.time) THEN excluded.time ELSE plate_recording_sources.time END',(event,source,stamp))
        return True
    def _valid_reading(self,name,item,prefix,threshold):
        text=item.get('plate');box=item.get('box')
        score,weakest=reading_score(item,text)
        policy=self.config.get('plate_format','international') if threshold is not None else 'international'
        if not plate_matches_format(text,policy):self.count('rejected',name);self.count(prefix+'rejected_format',name);return None
        if type(score) not in (int,float) or not math.isfinite(score) or not (threshold if threshold is not None else 0)<=score<=1:self.count('rejected',name);self.count(prefix+'rejected_confidence',name);return None
        if threshold is not None and weakest is not None and weakest<MIN_CHAR_PROB:self.count('rejected',name);self.count(prefix+'rejected_weak_character',name);return None
        if not isinstance(box,list) or len(box)!=4 or any(type(v) not in (int,float) or not 0<=v<=1 for v in box):self.count('rejected',name);self.count(prefix+'rejected_box',name);return None
        if weakest is not None and threshold is not None:self.count(prefix+'accepted_ocr_score',name)
        return text,score,box
    def _exact_decisions(self,name,items,now,observed,observed_sources,history,prefix):
        # Legacy criterion: format and threshold on every frame, identical text on
        # `confirmations` distinct frames within the observation window.
        seen=set()
        for item in items[:32]:
            reading=self._valid_reading(name,item,prefix,self.config['confidence'])
            if reading is None:continue
            text,score,box=reading
            if text in seen:continue
            seen.add(text)
            key=(name,text);count,last=observed.get(key,(0,now));observed[key]=(count+1,now)
            if history is not None:
                sources=observed_sources.setdefault(key,{})
                for old,last_seen in list(sources.items()):
                    if now-last_seen>=15:sources.pop(old)
                source=history.get('source')
                if isinstance(source,str) and re.fullmatch('[a-f0-9]{64}',source):sources[source]=now
            if count+1<self.config['confirmations']:self.count('waiting_confirmation',name);continue
            yield text,score,box,item,None
    def _consensus_decisions(self,name,items,now,observed,observed_sources,history,prefix):
        # Every structurally valid reading votes, also when its own text misses the
        # format or the threshold: policy and threshold apply to the voted result.
        store=history.setdefault('_consensus',{}) if history is not None else self.consensus
        tracks=[track for track in store.get(name,[]) if now-track['last']<CONSENSUS_WINDOW][-CONSENSUS_MAX_TRACKS:]
        store[name]=tracks;frame=object();threshold=self.config['confidence'];policy=self.config.get('plate_format','international')
        candidates=[]
        for item in items[:32]:
            reading=self._valid_reading(name,item,prefix,None)
            if reading is None:continue
            text,score,box=reading
            distributions,origin,invalid=character_distributions(item,text,score)
            for kind in invalid:self.count(prefix+'invalid_'+kind,name)
            quality=sum(distributions[index].get(character,0.0) for index,character in enumerate(text))/len(text)
            # OCR score of a reading scored on the OCR alone, None for an older worker.
            ocr_score=score if reading_score(item,text)[1] is not None else None
            candidates.append((quality,text,score,box,item,distributions,origin,ocr_score))
        candidates.sort(key=lambda candidate:-candidate[0])
        for quality,text,score,box,item,distributions,origin,ocr_score in candidates:
            self.count(prefix+'consensus_observations',name)
            matches=[(match,track) for track in tracks for match in (_compatible(track,text,box),) if match is not None]
            track=min(matches,key=lambda pair:pair[0])[1] if matches else None
            if track is None:
                track={'length':len(text),'frames':[],'scores':[],'last':now,'box':box,'text':text,'frame':None,'sources':{},'emitted':None}
                tracks.append(track)
                if len(tracks)>CONSENSUS_MAX_TRACKS:tracks.pop(0)
            elif track['frame'] is frame:
                # One vote per track and frame: votes come from distinct frames.
                self.count(prefix+'consensus_same_frame',name);continue
            track['frames']=(track['frames']+[(distributions,text,origin)])[-CONSENSUS_MAX_FRAMES:]
            track['scores']=(track.get('scores',[])+[ocr_score])[-CONSENSUS_MAX_FRAMES:]
            track['last']=now;track['box']=box;track['frame']=frame
            if history is not None:
                for old,last_seen in list(track['sources'].items()):
                    if now-last_seen>=CONSENSUS_WINDOW:track['sources'].pop(old)
                source=history.get('source')
                if isinstance(source,str) and re.fullmatch('[a-f0-9]{64}',source):track['sources'][source]=now
            voted,confidence,masses=consensus([(value,seen) for value,seen,_ in track['frames']])
            track['text']=voted;frames=len(track['frames'])
            if frames<self.config['confirmations']:self.count('waiting_confirmation',name);self.count(prefix+'consensus_waiting',name);continue
            # Tracks made only of OCR-scored readings: the weakest voted position
            # must reach MIN_CHAR_PROB and the mean OCR confidence the threshold,
            # as in the exact criterion. Older readings keep threshold on the vote.
            scores=track['scores'][-frames:]
            ocr_rule=len(scores)==frames and all(value is not None for value in scores)
            bound=MIN_CHAR_PROB if ocr_rule else threshold
            mean_ocr=sum(scores)/frames if ocr_rule else None
            ocr_ok=not ocr_rule or mean_ocr>=threshold
            final,final_confidence,decoded=voted,(round(mean_ocr,6) if ocr_rule else confidence),None
            accepted=plate_matches_format(voted,policy) and confidence>=bound and ocr_ok
            if not accepted and self.config.get('format_decode') is True and policy=='it_standard':
                if not any(kind=='alternatives' for _,_,kind in track['frames']):self.count(prefix+'format_decode_unavailable',name)
                else:
                    self.count(prefix+'format_decode_attempts',name);result=decode_it_standard(masses)
                    if result is not None and result[1]>=bound and ocr_ok:
                        final,final_confidence=result;accepted=True
                        decoded={'ocr_text':voted,'ocr_confidence':confidence,'policy':policy}
                        self.count(prefix+'format_decode_accepted',name)
                        if final!=voted:self.count(prefix+'format_decode_changed',name)
                    else:self.count(prefix+'format_decode_rejected',name)
            if not accepted:
                self.count('rejected',name)
                self.count(prefix+('consensus_rejected_confidence' if plate_matches_format(voted,policy) else 'consensus_rejected_format'),name);continue
            if track['emitted'] not in (None,final):
                # A track never yields a second, different plate: count, keep the first.
                self.count(prefix+'consensus_conflict',name);continue
            track['emitted']=final
            disagreeing=sum(1 for _,seen,_ in track['frames'] if seen!=final)
            if disagreeing:self.count(prefix+'consensus_disagreeing_frames',name,disagreeing)
            key=(name,final);observed[key]=(frames,now)
            if history is not None:
                sources=observed_sources.setdefault(key,{})
                for old,last_seen in list(sources.items()):
                    if now-last_seen>=CONSENSUS_WINDOW:sources.pop(old)
                sources.update(track['sources'])
            yield final,final_confidence,box,item,decoded
    def _record(self,name,items,stamp=None,history=None,frame=None):
        analysis_pass=history.get('analysis_pass') if history is not None else None
        second_pass=analysis_pass is not None
        deduplicate=second_pass or (history is None and (self.config['cameras'].get(name,{}).get('postprocess_motion',False) or name in self.sd_postprocess_channels()))
        if second_pass:plate_secondpass.validate_pass_config(analysis_pass,name,self.config,history.get('analysis_engine',''))
        now=datetime.fromisoformat(stamp).timestamp() if history is not None else time.monotonic()
        observed=history.setdefault('observed',{}) if history is not None else self.observed
        saved=history.setdefault('saved',{}) if history is not None else self.saved
        for key in [key for key,value in observed.items() if now-value[1]>=15]:observed.pop(key)
        for key in [key for key,value in saved.items() if now-value>=60]:saved.pop(key)
        recorded=history.setdefault('_recorded_events',{}) if history is not None else {}
        observed_sources=history.setdefault('_observed_sources',{}) if history is not None else {}
        for old in list(recorded):
            if old not in saved:recorded.pop(old)
        for old in list(observed_sources):
            if old not in observed:observed_sources.pop(old)
        self.count('historical_candidates' if history is not None else 'candidates',name,len(items))
        camera=name[7:].rsplit('-',1)[0];prefix='historical_' if history is not None else ''
        mode=self.config.get('decision','auto')
        if mode=='auto':mode='consensus' if any(isinstance(item,dict) and reading_score(item,item.get('plate'))[1] is not None for item in items[:32]) else 'exact'
        decide=self._consensus_decisions if mode=='consensus' else self._exact_decisions
        for text,score,box,item,decoded in decide(name,items,now,observed,observed_sources,history,prefix):
            key=(name,text)
            if key in saved:
                # 2026-11-30: while the plate stays in view its 60 s window is renewed; it used to
                # expire from the first save, so a parked car was saved again every minute.
                saved[key]=now
                if history is not None and key in recorded:
                    with self.database() as db:
                        for source,source_time in observed_sources.get(key,{}).items():self.bind_recording_source(db,recorded[key],source,name,text,source_time)
                self.count('deduplicated',name);continue
            event_stamp=stamp or self.clock().isoformat(timespec='seconds')
            event_time=datetime.fromisoformat(event_stamp.replace('Z','+00:00'))
            if event_time.tzinfo is None:raise ValueError('Orario lettura privo di fuso orario.')
            event_stamp=event_time.astimezone(timezone.utc).isoformat(timespec='seconds')
            if event_time<self.retention_cutoff():
                saved[key]=now;self.count(prefix+'expired',name);continue
            origin=hashlib.sha256((history['source']+name+text+str(int(now)//60)).encode()).hexdigest() if history is not None else None
            if deduplicate and origin is None:origin=hashlib.sha256(('live:'+name+text+str(int(event_time.timestamp())//60)).encode()).hexdigest()
            if origin and not second_pass:
                with self.database() as db:
                    prior=db.execute('SELECT event FROM plate_sources WHERE source=?',(origin,)).fetchone()
                    if prior:
                        if history is not None:
                            for source,source_time in observed_sources.get(key,{}).items():self.bind_recording_source(db,prior[0],source,name,text,source_time)
                            recorded[key]=prior[0]
                        continue
            stamp=event_stamp;ident=uuid.uuid4().hex;image='';full_image=''
            duplicate=None
            try:
                with self.database() as db:
                    if deduplicate:
                        db.execute('BEGIN IMMEDIATE')
                        duplicate=plate_secondpass.find_duplicate(db,origin=origin,channel=name,text=text,stamp=stamp,cutoff=self.retention_cutoff())
                        if not duplicate:
                            duplicate=plate_secondpass.find_stay(db,channel=name,text=text,stamp=stamp,box=box,cutoff=self.retention_cutoff())
                            if duplicate:self.count(prefix+'stay_merged',name)
                    if duplicate:plate_secondpass.bind_source(db,origin,duplicate)
                    else:
                        if frame is not None:
                            # Both images are mandatory for new runtime calls. A failed
                            # pair is rolled back and may be retried by the next frame.
                            if self.archive is None or not isinstance(frame,bytes):raise ValueError('Fotogramma completo non disponibile.')
                            try:
                                full_image=self.archive.save_snapshot(camera,stamp,frame,max_bytes=3*1024**2)
                                raw=base64.b64decode(item['snapshot'],validate=True) if isinstance(item.get('snapshot'),str) and len(item['snapshot'])<=700000 else b''
                                image=self.archive.save_snapshot(camera,stamp,raw)
                            except (OSError,ValueError,sqlite3.Error):
                                self.state['message']='Lettura non salvata: verificare immagini, cartella e quota archivio.'
                                raise
                        elif self.archive and item.get('snapshot'):
                            try:
                                raw=base64.b64decode(item['snapshot'],validate=True) if isinstance(item['snapshot'],str) and len(item['snapshot'])<=700000 else b''
                                image=self.archive.save_snapshot(camera,stamp,raw)
                            except (OSError,ValueError,sqlite3.Error):self.state['message']='Lettura salvata senza immagine: verificare cartella e quota archivio.'
                        db.execute('INSERT INTO plates VALUES (?,?,?,?,?,?)',(ident,camera,stamp,text,score,json.dumps(box)))
                        db.execute('INSERT INTO plate_media VALUES (?,?,?)',(ident,image,name.rsplit('-',1)[-1]))
                        if full_image:db.execute('INSERT INTO plate_frames VALUES (?,?)',(ident,full_image))
                        if origin:db.execute('INSERT INTO plate_sources VALUES (?,?)',(origin,ident))
                        if decoded:db.execute('INSERT INTO plate_decodings VALUES (?,?,?,?)',(ident,decoded['ocr_text'],decoded['ocr_confidence'],decoded['policy']))
                    if history is not None:
                        for source,source_time in observed_sources.get(key,{}).items():self.bind_recording_source(db,duplicate or ident,source,name,text,source_time)
            except Exception:
                # Il ritaglio e' provvisorio finche' la lettura non e' stata confermata nel DB.
                for provisional in (image,full_image):
                    if provisional and self.archive:
                        try:self.archive.remove_snapshot(provisional)
                        except (OSError,ValueError,sqlite3.Error) as error:self.failure('snapshot_cleanup',camera,error)
                raise
            # Un commit fallito deve poter essere ritentato dal prossimo fotogramma.
            saved[key]=now
            if history is not None:recorded[key]=duplicate or ident
            if duplicate:self.count('historical_pass_deduplicated' if history is not None else 'live_pass_deduplicated',name);continue
            removed=self.cleanup()
            if ident in removed:
                expired=datetime.fromisoformat(stamp.replace('Z','+00:00'))<self.retention_cutoff()
                self.count(prefix+('expired' if expired else 'not_retained'),name);continue
            self.state['detections']+=1;self.count('historical_saved' if history is not None else 'saved',name)
            if decoded:self.count(prefix+'format_decoded_saved',name)
    def retention_cutoff(self):return (self.clock()-timedelta(days=self.config['retention_days'])).replace(microsecond=0)
    def cleanup(self):
        cutoff=(self.retention_cutoff()).isoformat(timespec='seconds')
        with self.config_lock:
            with self.database() as db:
                rows=db.execute("SELECT p.id,p.time,COALESCE(m.image,''),COALESCE(f.image,'') FROM plates p LEFT JOIN plate_media m ON m.id=p.id LEFT JOIN plate_frames f ON f.id=p.id WHERE julianday(p.time)<julianday(?) OR p.id IN (SELECT id FROM plates ORDER BY time DESC LIMIT -1 OFFSET 100000)",(cutoff,)).fetchall()
            if rows:self.history_admin.delete_rows(rows,reset_observations=False)
            else:self.history_admin.collect_media()
        return {row[0] for row in rows}
    def event(self,ident):
        with self.database() as db:
            row=db.execute('SELECT p.id,p.camera,p.time,p.plate,p.confidence,m.image,m.lens FROM plates p LEFT JOIN plate_media m ON m.id=p.id WHERE p.id=?',(ident,)).fetchone()
        return row
    async def maintenance_thread(self, callback):
        # Shutdown cannot abandon a thread that may still unlink expired images.
        task=asyncio.create_task(asyncio.to_thread(callback));cancelled=None
        while not task.done():
            try:await asyncio.shield(task)
            except asyncio.CancelledError as error:cancelled=cancelled or error
            except BaseException:break
        if cancelled is not None:
            try:task.result()
            except BaseException:pass
            raise cancelled
        return task.result()
    async def startup(self):
        # Complete the first maintenance before HTTP becomes ready. A standalone
        # run uses the same gate and does not duplicate a context-started cleanup.
        async with self.startup_lock:
            if self.startup_at is not None:return
            await self.maintenance_thread(self.cleanup)
            await self.history_admin.collect_media_async()
            self.startup_at=time.monotonic()
    async def run(self):
        fingerprints={}
        try:
            await self.startup()
            last_cleanup=last_image_gc=self.startup_at
            while True:
                try:
                    if time.monotonic()-last_image_gc>30:
                        await self.history_admin.collect_media_async();last_image_gc=time.monotonic()
                    if time.monotonic()-last_cleanup>3600:
                        await self.maintenance_thread(self.cleanup)
                        last_cleanup=time.monotonic()
                    self.report();desired=self.desired()
                    # The worker starts before the captures: its `image_hr`
                    # capability decides native or reduced FFmpeg output.
                    if desired and (self.process is None or self.process.returncode is not None):await self.start_worker()
                    native=bool(desired) and getattr(self,'worker_capabilities',{}).get('image_hr') is True
                    for name,task in list(self.tasks.items()):
                        if task.done() or name not in desired or fingerprints.get(name)!=(ip_cameras.source_url(desired[name]),input_url(self.archive,name,desired[name]),self.config['interval'],native):
                            task.cancel();await asyncio.gather(task,return_exceptions=True);self.tasks.pop(name);self.latest.pop(name,None)
                    for name,ch in desired.items():
                        if name not in self.tasks:
                            self.tasks[name]=asyncio.create_task(self.capture(name,ch,native));fingerprints[name]=(ip_cameras.source_url(ch),input_url(self.archive,name,ch),self.config['interval'],native)
                    if not desired:
                        await stop_process(self.process);self.process=None;self.state['message']='Riconoscimento targhe disattivato';await asyncio.sleep(1);continue
                    for name in list(self.latest):
                        if name not in desired:continue
                        image,stamp,frame_native=self.latest.pop(name)
                        # The 1920 px copy is what the detector sees and what is saved.
                        body,image=await asyncio.to_thread(plate_backfill.frame_body,image,self.config['cameras'][name]['roi'],native=frame_native)
                        if not native:body.pop('image_hr',None)
                        self.process.stdin.write(json.dumps(body).encode()+b'\n');await self.process.stdin.drain()
                        result=json.loads(await asyncio.wait_for(self.process.stdout.readline(),20))
                        if 'error' in result:raise ValueError('Analisi non disponibile.')
                        if name not in self.desired(): continue
                        await asyncio.to_thread(self.record,name,result.get('items',[]),stamp,None,image);self.state['analysed']+=1;self.count('analysed',name);self.state['message']='Analisi locale attiva · letture automatiche da verificare'
                    await asyncio.sleep(.1)
                except (OSError,ValueError,asyncio.TimeoutError,BrokenPipeError,sqlite3.Error) as error:
                    self.failure('analysis','',error)
                    self.state['message']='Analisi sospesa: verificare motore, modelli e collegamento. Nuovo tentativo tra 10 secondi.'
                    await stop_process(self.process);self.process=None;await asyncio.sleep(10)
        finally:
            for task in self.tasks.values():task.cancel()
            await asyncio.gather(*self.tasks.values(),return_exceptions=True)
            await stop_process(self.process);self.job.close();self.report(True,'stopped')


def install(app,base,rows,admin,access,protect):
    from aiohttp import web
    service=Recognition(base,rows,protect,app.get('recording_archive'));service.backfill=plate_backfill.Backfill(service);app['plate_recognition']=service
    service.live_postprocess=LivePostprocess(service)
    if service.archive:
        service.archive.motion_ocr_requested=service.postprocess_channels
        service.archive.on_live_motion=service.live_postprocess.submit
        service.archive.on_live_motion_skipped=service.live_postprocess.note_skipped
    async def config(request):
        admin(request,request.method!='GET')
        if request.method=='POST':
            try:service.save(await request.json())
            except (ValueError,OSError):raise web.HTTPBadRequest(text='Impostazioni targhe non valide o non salvate.') from None
        return web.json_response({'config':service.config,'status':dict(service.state),'backfill':dict(service.backfill.state),'postprocess':service.live_postprocess.public(),'diagnostics':dict(service.metrics),'installed':(service.base/'plate-worker'/'plate_worker.exe').is_file(),'cameras':[{'name':name,'label':ch['label'],'sd_events':ch['row'].get('provider','hikvision')=='hikvision'} for name,ch in ip_cameras.channels(rows()).items()]})
    async def backfill(request):
        admin(request,request.method!='GET')
        if request.method=='POST':
            try:
                body=await request.json()
                if not isinstance(body,dict) or set(body)-{'action','days'}:raise ValueError('Richiesta recupero non valida.')
                if body.get('action')=='start':service.backfill.start(body.get('days',7))
                elif body.get('action')=='cancel':service.backfill.cancel()
                else:raise ValueError('Azione recupero non valida.')
            except (ValueError,OSError) as error:raise web.HTTPBadRequest(text=str(error) if isinstance(error,ValueError) else 'Recupero non disponibile.') from None
        return web.json_response(dict(service.backfill.state),headers={'Cache-Control':'no-store'})
    async def events(request):
        camera=request.match_info['camera'];access.require(request,'ip:'+camera,'plates')
        try:
            start=datetime.fromisoformat(request.query['start'].replace('Z','+00:00'));end=datetime.fromisoformat(request.query['end'].replace('Z','+00:00'))
            if start.tzinfo is None or end.tzinfo is None or not timedelta(0)<end-start<=timedelta(hours=26):raise ValueError()
        except (KeyError,ValueError):raise web.HTTPBadRequest(text='Scegliere un giorno valido.') from None
        with service.database() as db:
            records=db.execute('SELECT time,plate,confidence FROM plates WHERE camera=? AND time>=? AND time<? ORDER BY time DESC LIMIT 500',(camera,start.astimezone(timezone.utc).isoformat(timespec='seconds'),end.astimezone(timezone.utc).isoformat(timespec='seconds'))).fetchall()
        return web.json_response({'items':[{'time':t,'plate':p,'confidence':c} for t,p,c in records]},headers={'Cache-Control':'no-store'})
    def period(request):
        try:
            if 'start' not in request.query and 'end' not in request.query:
                now=datetime.now(timezone.utc);start=now-timedelta(days=service.config['retention_days']);end=now+timedelta(seconds=1)
            else:
                start=datetime.fromisoformat(request.query['start'].replace('Z','+00:00'));end=datetime.fromisoformat(request.query['end'].replace('Z','+00:00'))
                if start.tzinfo is None or end.tzinfo is None or not timedelta(0)<end-start<=timedelta(hours=26):raise ValueError()
            offset=int(request.query.get('offset','0'))
            if not 0<=offset<=100000:raise ValueError()
            return start.astimezone(timezone.utc).isoformat(timespec='seconds'),end.astimezone(timezone.utc).isoformat(timespec='seconds'),offset
        except (KeyError,ValueError):raise web.HTTPBadRequest(text='Scegliere un giorno valido.') from None
    async def history(request):
        def permitted():
            access.require(request)
            if not access.plates_enabled(request):raise web.HTTPForbidden(text='Targhe riconosciute non abilitate per questo utente o PC.')
            return {key:row for key,row in rows().items() if row['enabled'] and access.allowed(request,'ip:'+key,'plates')}
        allowed=permitted();correlation_allowed=dict(allowed);camera=request.query.get('camera','')
        if camera:
            access.require(request,'ip:'+camera,'plates')
            allowed={key:row for key,row in correlation_allowed.items() if key==camera}
        start,end,offset=period(request);group=request.query.get('group','');seed=request.query.get('passages','')
        if group not in ('','plate') or group and seed:raise web.HTTPBadRequest(text='Selezione storico non valida.')
        search=''
        if request.method=='POST':
            access.origin(request)
            try:body=await request.json()
            except ValueError:raise web.HTTPBadRequest(text='Ricerca targa non valida.') from None
            if not isinstance(body,dict) or set(body)-{'query'} or not isinstance(body.get('query',''),str) or not re.fullmatch('[A-Za-z0-9 -]{0,32}',body.get('query','')):raise web.HTTPBadRequest(text='Inserire lettere o numeri della targa.')
            search=re.sub('[ -]','',body.get('query','')).upper()
            if len(search)>12:raise web.HTTPBadRequest(text='Inserire fino a 12 caratteri della targa.')
        aliases={};corrections=service.base/'plate_corrections.json'
        if corrections.is_file():
            try:
                raw=corrections.read_bytes()
                if len(raw)>32768:raise ValueError()
                value=json.loads(raw)
                if not isinstance(value,dict) or type(value.get('version')) is not int or value['version']!=1 or not isinstance(value.get('aliases'),dict) or len(value['aliases'])>128:raise ValueError()
                aliases=dict(value['aliases'])
                if any(not isinstance(k,str) or not isinstance(v,str) or not re.fullmatch('[A-Z0-9]{5,12}',k) or not re.fullmatch('[A-Z0-9]{5,12}',v) for k,v in aliases.items()):raise ValueError()
                aliases={k:v for k,v in aliases.items() if k!=v}
                for key in aliases:
                    seen={key};target=aliases[key]
                    while target in aliases:
                        if target in seen:raise ValueError()
                        seen.add(target);target=aliases[target]
                    aliases[key]=target
            except (OSError,ValueError,TypeError,KeyError):raise web.HTTPServiceUnavailable(text='Verificare il file protetto delle correzioni targhe.') from None
        text=None
        if seed:
            if not re.fullmatch('[a-f0-9]{32}',seed):raise web.HTTPBadRequest(text='Selezione storico non valida.')
            event=service.event(seed)
            if not event:raise web.HTTPNotFound(text='Lettura non disponibile.')
            access.require(request,'ip:'+event[1],'plates')
            if event[1] not in allowed:raise web.HTTPForbidden(text='Telecamera non disponibile.')
            if datetime.fromisoformat(event[2].replace('Z','+00:00'))<service.retention_cutoff():raise web.HTTPNotFound(text='Lettura non disponibile.')
            text=aliases.get(event[3],event[3])
        def temporal_matches(records):
            # A reference may absorb only direct, equal-length one-character
            # neighbours. Inferred rows never become references: no transitive drift.
            confirmed=set(aliases.values());groups={};patterns={};events=[]
            for ident,cam,stamp,raw,score in records:
                value=aliases.get(raw,raw)
                if not isinstance(value,str) or not re.fullmatch('[A-Z0-9]{5,12}',value):continue
                when=datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp()
                item=(when,ident,cam,value,float(score or 0),value in confirmed)
                groups.setdefault(value,{}).setdefault(cam,{'items':[],'removed':{}})['items'].append(item);events.append(item)
            for value,buckets in groups.items():
                for bucket in buckets.values():bucket['items'].sort()
                for index in range(len(value)):patterns.setdefault(value[:index]+'?'+value[index+1:],set()).add(value)
            def boundary(items,when,right=False):
                lo=0;hi=len(items)
                while lo<hi:
                    mid=(lo+hi)//2
                    if items[mid][0]<when or right and items[mid][0]==when:lo=mid+1
                    else:hi=mid
                return lo
            def available(bucket,index):
                removed=bucket['removed'];trail=[]
                while index in removed:trail.append(index);index=removed[index]
                for old in trail:removed[old]=index
                return index
            inferred={};references=set()
            for when,ident,cam,value,score,known in sorted(events,key=lambda r:(r[5],r[4],r[0],r[1]),reverse=True):
                if ident in inferred:continue
                references.add(ident);candidates=set()
                for index in range(len(value)):candidates.update(patterns[value[:index]+'?'+value[index+1:]])
                candidates.discard(value)
                for other in candidates:
                    if other in confirmed:continue
                    for camera,bucket in groups[other].items():
                        if camera==cam:continue
                        items=bucket['items'];lo=boundary(items,when-60,True);hi=boundary(items,when+60)
                        index=available(bucket,lo)
                        while index<hi:
                            candidate=items[index][1]
                            if candidate not in inferred and candidate not in references:inferred[candidate]=value
                            bucket['removed'][index]=available(bucket,index+1);index=available(bucket,index)
            return inferred
        def collect():
            items=[];records=[]
            if not allowed:return items,False,text
            marks=','.join('?' for _ in allowed);fields='p.id,p.camera,p.time,p.normalized_plate AS plate,p.confidence,m.image,m.lens,p.plate AS ocr_plate'
            prefix='WITH corrected AS (SELECT original.*,canonical_plate(original.id,original.plate) AS normalized_plate FROM plates original),'
            where='p.camera IN ('+marks+') AND p.time>=? AND p.time<?';params=(*allowed,start,end)
            if search:where+=' AND (instr(p.normalized_plate,?)>0 OR instr(p.plate,?)>0)';params+=(search,search)
            video_windows={}
            if service.archive and service.archive.config['directory']:
                with service.archive.database() as archive_db:
                    windows=archive_db.execute("SELECT camera,MIN(start),MAX(end) FROM files WHERE removed=0 AND (path LIKE '%.mp4' OR path LIKE '%.mkv') GROUP BY camera").fetchall()
                for cam,begin,finish in windows:
                    try:video_windows[cam]=(datetime.fromisoformat(begin.replace('Z','+00:00')).timestamp(),datetime.fromisoformat(finish.replace('Z','+00:00')).timestamp())
                    except (ValueError,AttributeError):video_windows[cam]=None
            def may_have_video(cam,stamp):
                if cam not in video_windows:return False
                window=video_windows[cam]
                if window is None:return True
                when=datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp()
                return window[0]<=when<window[1]
            # Catalog tombstones outlive quota rotation. Native vendor tokens
            # were never persisted; only a positive plate_sources hash match
            # identifies the original copied SD clip. An in-memory interval
            # index avoids a full catalog scan per reading, without LIMIT loss.
            sd_index={};sd_by_id={}
            live_origin_index={};source_catalog={}
            if service.archive and service.archive.config['directory']:
                with service.archive.database() as inventory:
                    rows=inventory.execute("SELECT f.id,f.camera,f.start,f.end,s.lens FROM files f LEFT JOIN live_files l ON l.id=f.id LEFT JOIN periodic_sd_files s ON s.id=f.id WHERE l.id IS NULL AND f.path LIKE '%.mp4' AND f.camera IN ("+marks+") AND julianday(f.start)<julianday(?) AND julianday(f.end)>julianday(?)",(*allowed,end,start)).fetchall()
                for file_id,cam,begin,finish,source_lens in rows:
                    if not re.fullmatch('[a-f0-9]{64}',file_id or ''):continue
                    try:
                        a=datetime.fromisoformat(begin.replace('Z','+00:00')).timestamp();b=datetime.fromisoformat(finish.replace('Z','+00:00')).timestamp()
                    except (ValueError,AttributeError,OverflowError):continue
                    if a>=b:continue
                    sd_by_id[file_id]=(cam,begin,finish,source_lens)
                    sd_index.setdefault(cam,[]).append((a,b,file_id,begin,finish,source_lens))
                with service.archive.database() as inventory:
                    live_rows=inventory.execute("SELECT f.id,f.camera,f.start,f.end,l.lens FROM files f JOIN live_files l ON l.id=f.id WHERE f.camera IN ("+marks+") AND l.format IN ('mp4','mkv') AND (f.path LIKE '%.mp4' OR f.path LIKE '%.mkv') AND julianday(f.start)<julianday(?) AND julianday(f.end)>julianday(?)",(*allowed,end,start)).fetchall()
                for file_id,cam,begin,finish,lens in live_rows:
                    if not re.fullmatch('[a-f0-9]{64}',file_id or ''):continue
                    try:a=datetime.fromisoformat(begin.replace('Z','+00:00')).timestamp();b=datetime.fromisoformat(finish.replace('Z','+00:00')).timestamp()
                    except (ValueError,AttributeError,OverflowError):continue
                    if a<b:live_origin_index.setdefault(cam,[]).append((a,b,file_id,lens))
                for cam,clips in tuple(live_origin_index.items()):
                    clips.sort();maximum=float('-inf');end_prefix=[]
                    for clip in clips:maximum=max(maximum,clip[1]);end_prefix.append(maximum)
                    live_origin_index[cam]=([clip[0] for clip in clips],end_prefix,clips)
                for cam,clips in tuple(sd_index.items()):
                    clips.sort();maximum=float('-inf');end_prefix=[]
                    for clip in clips:maximum=max(maximum,clip[1]);end_prefix.append(maximum)
                    sd_index[cam]=([clip[0] for clip in clips],end_prefix,clips)
            with service.database() as db:
                scope=','.join('?' for _ in correlation_allowed)
                cutoff=service.retention_cutoff().isoformat(timespec='seconds')
                now=datetime.now(timezone.utc).isoformat(timespec='seconds')
                observations=db.execute('SELECT id,camera,time,plate,confidence FROM plates WHERE camera IN ('+scope+') AND time>=? AND time<=? ORDER BY time DESC',(*correlation_allowed,cutoff,now)).fetchall()
                inferred=temporal_matches(observations)
                db.create_function('canonical_plate',2,lambda ident,raw:inferred.get(ident,aliases.get(raw,raw)))
                db.create_function('temporal_inferred',1,lambda ident:int(ident in inferred))
                selected=inferred.get(seed,text)
                if selected is not None:where+=' AND p.normalized_plate=?';params+=selected,
                if group:
                    records=db.execute(prefix+'visible AS (SELECT '+fields+',COUNT(*) OVER(PARTITION BY p.normalized_plate) AS passages,SUM(temporal_inferred(p.id)) OVER(PARTITION BY p.normalized_plate) AS temporal_passages,ROW_NUMBER() OVER(PARTITION BY p.normalized_plate ORDER BY p.time DESC,p.id) AS rank FROM corrected p LEFT JOIN plate_media m ON m.id=p.id WHERE '+where+') SELECT id,camera,time,plate,confidence,image,lens,ocr_plate,passages,temporal_passages FROM visible WHERE rank=1 ORDER BY time DESC,id LIMIT 101 OFFSET ?',(*params,offset)).fetchall()
                else:
                    records=db.execute(prefix[:-1]+' SELECT '+fields+' FROM corrected p LEFT JOIN plate_media m ON m.id=p.id WHERE '+where+' ORDER BY p.time DESC,p.id'+('' if seed else ' LIMIT 101 OFFSET ?'),params if seed else (*params,offset)).fetchall()
                def frame_path(ident):
                    full=db.execute('SELECT image FROM plate_frames WHERE id=?',(ident,)).fetchone()
                    return service.archive.snapshot_path(full[0]) if service.archive and full and full[0] else None
                def ordered_sources(sources,stamp):
                    def instant(value):return datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()
                    return sorted(sources,key=lambda source:(instant(source.get('time') or stamp),instant(source['start']),instant(source['end']),source['key']),reverse=True)
                def sd_references(row):
                    ident,cam,stamp,_,_,_,lens=row[:7]
                    if not service.archive or not service.archive.config['directory'] or allowed[cam].get('provider','hikvision')!='hikvision':return []
                    explicit=[]
                    for file_id,source_time in db.execute('SELECT file_id,time FROM plate_recording_sources WHERE event=?',(ident,)):
                        if file_id not in sd_by_id:
                            with service.archive.database() as inventory:
                                found=inventory.execute("SELECT f.camera,f.start,f.end,s.lens FROM files f LEFT JOIN live_files l ON l.id=f.id LEFT JOIN periodic_sd_files s ON s.id=f.id WHERE f.id=? AND l.id IS NULL AND f.path LIKE '%.mp4'",(file_id,)).fetchone()
                            sd_by_id[file_id]=found
                        found=sd_by_id[file_id]
                        if not found or not re.fullmatch('[a-f0-9]{64}',file_id or ''):continue
                        camera,begin,finish,source_lens=found
                        if camera!=cam or source_lens is not None and str(source_lens)!=str(lens or '1'):continue
                        try:
                            a=datetime.fromisoformat(begin.replace('Z','+00:00'));b=datetime.fromisoformat(finish.replace('Z','+00:00'));observed=datetime.fromisoformat(source_time.replace('Z','+00:00'))
                            if observed.tzinfo is None or not a<=observed<b:continue
                        except (ValueError,AttributeError,TypeError):continue
                        explicit.append({'key':file_id,'start':begin,'end':finish,'lens':str(lens or '1'),'time':source_time})
                    if cam not in sd_index:return ordered_sources(explicit,stamp)
                    lens=lens or '1';when=datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp()
                    starts,prefix,clips=sd_index[cam];position=bisect_right(starts,when)-1;result=list(explicit)
                    known={source['key'] for source in result}
                    while position>=0 and prefix[position]>when:
                        a,b,file_id,begin,finish,source_lens=clips[position];position-=1
                        if file_id in known or b<=when or source_lens is not None and str(source_lens)!=str(lens):continue
                        # OCR before aliases/corrections, not the current label.
                        origin=hashlib.sha256((file_id+'cam-ip-'+cam+'-'+str(lens)+row[7]+str(int(when)//60)).encode()).hexdigest()
                        if db.execute('SELECT 1 FROM plate_sources WHERE source=? AND event=?',(origin,ident)).fetchone():
                            result.append({'key':file_id,'start':begin,'end':finish,'lens':str(lens)})
                    return ordered_sources(result,stamp)
                def catalog_origin(file_id,cam,lens,source_time=None):
                    if not service.archive or not service.archive.config['directory']:return None
                    if file_id not in source_catalog:
                        with service.archive.database() as inventory:
                            source_catalog[file_id]=inventory.execute("SELECT f.camera,f.start,f.end,l.id,l.lens,l.format,s.lens,f.path FROM files f LEFT JOIN live_files l ON l.id=f.id LEFT JOIN periodic_sd_files s ON s.id=f.id WHERE f.id=?",(file_id,)).fetchone()
                    found=source_catalog[file_id]
                    if not found:return None
                    camera,begin,finish,live_id,live_lens,format,sd_lens,path=found
                    if camera!=cam or not path.endswith(('.mp4','.mkv')):return None
                    source_lens=live_lens if live_id else sd_lens
                    if source_lens is not None and str(source_lens)!=str(lens):return None
                    if live_id and (format not in ('mp4','mkv') or not path.endswith('.'+format)):return None
                    if source_time is not None:
                        try:
                            a=datetime.fromisoformat(begin.replace('Z','+00:00'));b=datetime.fromisoformat(finish.replace('Z','+00:00'));observed=datetime.fromisoformat(source_time.replace('Z','+00:00'))
                            if observed.tzinfo is None or not a<=observed<b: return None
                        except (ValueError,AttributeError,TypeError):return None
                    return 'continuous' if live_id else 'sd'
                def reading_origins(row,sd_sources):
                    ident,cam,stamp,_,_,_,lens=row[:7];lens=lens or '1';origins={'sd'} if sd_sources else set()
                    when=datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp();channel='cam-ip-'+cam+'-'+str(lens)
                    for file_id,source_time in db.execute('SELECT file_id,time FROM plate_recording_sources WHERE event=?',(ident,)):
                        if not isinstance(file_id,str) or not re.fullmatch('[a-f0-9]{64}',file_id):continue
                        origin=catalog_origin(file_id,cam,lens,source_time)
                        if origin=='continuous':origins.add(origin)
                    if cam in live_origin_index:
                        starts,prefix,clips=live_origin_index[cam];position=bisect_right(starts,when)-1
                        while position>=0 and prefix[position]>when:
                            a,b,file_id,source_lens=clips[position];position-=1
                            if b<=when or str(source_lens)!=str(lens):continue
                            source=hashlib.sha256((file_id+channel+row[7]+str(int(when)//60)).encode()).hexdigest()
                            if db.execute('SELECT 1 FROM plate_sources WHERE source=? AND event=?',(source,ident)).fetchone():origins.add('continuous')
                    source=hashlib.sha256(('live:'+channel+row[7]+str(int(when)//60)).encode()).hexdigest()
                    if db.execute('SELECT 1 FROM plate_sources WHERE source=? AND event=?',(source,ident)).fetchone():origins.add('live')
                    return [origin for origin in ('sd','continuous','live') if origin in origins] or ['unknown']
                def format_decoding(ident):
                    found=db.execute('SELECT ocr_text,ocr_confidence,policy FROM plate_decodings WHERE id=?',(ident,)).fetchone()
                    return {'ocr_text':found[0],'ocr_confidence':found[1],'policy':found[2]} if found else None
                def payload(row):
                    ident,cam,stamp,value,score,image,lens=row[:7]
                    snapshot=service.archive.snapshot_path(image) if service.archive and image else None
                    video=service.archive.video_at(cam,stamp,lens or '1') if service.archive and may_have_video(cam,stamp) else None
                    sources=sd_references(row)
                    origins=reading_origins(row,sources);video_origin=catalog_origin(video['id'],cam,lens or '1') if video else 'sd' if sources else None
                    return {'id':ident,'camera':cam,'label':allowed[cam]['label'],'lens':lens or '1','time':stamp,'plate':value,'confidence':score,'ocr_plate':row[7],'correction_kind':'temporal' if ident in inferred else 'confirmed' if row[7] in aliases else '','snapshot':'/api/plate-events/'+ident+'/snapshot' if snapshot else None,'frame':'/api/plate-events/'+ident+'/frame' if frame_path(ident) else None,'video':bool(video),'video_key':video['id'] if video else sources[0]['key'] if sources else None,'sd_sources':sources,'sd_source':sources[0] if sources else None,'reading_origins':origins,'video_origin':video_origin,'format_decoded':format_decoding(ident)}
                videos={}
                for row in (records if seed else records[:100]):
                    item=payload(row)
                    if group:
                        # The preview belongs to the newest passage with a retained video,
                        # never to an older photograph chosen just because it still exists.
                        item['passages']=row[8];item['temporal_passages']=row[9];item['preview']=dict(item) if item['video'] else None
                    variants=[item]
                    if seed:
                        variants.extend({**item,'video':False,'video_key':source['key'],'sd_source':source,'video_origin':'sd'} for source in item['sd_sources'] if source['key']!=item['video_key'])
                    for item in variants:
                        if seed:
                            key=item['video_key'] or 'event:'+item['id']
                            if key in videos:
                                previous=videos[key];previous['reading_count']+=1;previous['first_reading']=min(previous['first_reading'],item['time']);continue
                            item['reading_count']=1;item['first_reading']=item['time'];item['last_reading']=item['time'];videos[key]=item
                        items.append(item)
                if group and video_windows:
                    waiting={item['plate']:item for item in items if item['preview'] is None}
                    if waiting:
                        choices=','.join('?' for _ in waiting)
                        candidates=db.execute(prefix[:-1]+' SELECT '+fields+' FROM corrected p LEFT JOIN plate_media m ON m.id=p.id WHERE '+where+' AND p.normalized_plate IN ('+choices+') ORDER BY p.time DESC,p.id',(*params,*waiting))
                        for candidate in candidates:
                            value=candidate[3]
                            if value not in waiting or candidate[0]==waiting[value]['id'] or not may_have_video(candidate[1],candidate[2]):continue
                            preview=payload(candidate)
                            if preview['video']:waiting.pop(value)['preview']=preview
                            if not waiting:break
            return (items[offset:offset+100],len(items)>offset+100,selected) if seed else (items,len(records)>100,selected)
        items,more,selected=await asyncio.to_thread(collect)
        current=permitted()
        if any(key not in current or current[key]['label']!=row['label'] for key,row in correlation_allowed.items()):raise web.HTTPForbidden(text='Permessi aggiornati: riaprire lo storico.')
        active={name[7:].rsplit('-',1)[0] for name in ip_cameras.channels(rows()) if service.config['cameras'].get(name,{}).get('enabled')}
        choices=[{'id':key,'label':row['label'],'sd_events':row.get('provider','hikvision')=='hikvision'} for key,row in current.items() if key in active]
        return web.json_response({'items':items,'cameras':choices,'next_offset':offset+100 if more else None,'mode':'groups' if group else 'passages' if seed else 'events','plate':selected,'can_manage_history':bool(getattr(access,'can_manage',lambda r:False)(request))},headers={'Cache-Control':'no-store'})
    def authorized_event(request):
        row=service.event(request.match_info['event'])
        if not row:raise web.HTTPNotFound(text='Lettura non disponibile.')
        access.require(request,'ip:'+row[1],'plates')
        return row
    async def snapshot(request):
        row=authorized_event(request);path=service.archive.snapshot_path(row[5]) if service.archive and row[5] else None
        if not path:raise web.HTTPNotFound(text='Immagine non disponibile o rimossa dalla rotazione.')
        return web.FileResponse(path,headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    async def frame(request):
        row=authorized_event(request)
        with service.database() as db:full=db.execute('SELECT image FROM plate_frames WHERE id=?',(row[0],)).fetchone()
        path=service.archive.snapshot_path(full[0]) if service.archive and full and full[0] else None
        if not path:raise web.HTTPNotFound(text='Fotogramma completo non disponibile.')
        return web.FileResponse(path,headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    async def purge(request):
        if not getattr(access,'can_manage',lambda r:False)(request):raise web.HTTPForbidden(text='Accedere come amministratore per eliminare lo storico.')
        access.origin(request)
        try:
            body=await request.json()
            if not isinstance(body,dict):raise ValueError('Richiesta non valida.')
            actor=getattr(access,'owner',lambda r:'')(request)
            if body.get('action')=='preview' and not set(body)-{'action','through','missing_screenshots'}:
                result=await asyncio.to_thread(service.history_admin.preview,body.get('through'),body.get('missing_screenshots',False),actor,lambda:bool(access.can_manage(request)))
            elif body.get('action')=='delete' and set(body)=={'action','token'}:
                result=await asyncio.to_thread(service.history_admin.delete,body['token'],actor,lambda:bool(access.can_manage(request)))
            else:raise ValueError('Richiesta non valida.')
        except Denied:raise web.HTTPForbidden(text='Accesso amministratore revocato.') from None
        except Changed as error:raise web.HTTPConflict(text=str(error)) from None
        except ValueError:raise web.HTTPBadRequest(text='Data o richiesta di eliminazione non valida.') from None
        except (OSError,sqlite3.Error):raise web.HTTPServiceUnavailable(text='Impossibile verificare le immagini: nessuna nuova eliminazione autorizzata.') from None
        if not getattr(access,'can_manage',lambda r:False)(request):raise web.HTTPForbidden(text='Accesso amministratore revocato.')
        return web.json_response(result,headers={'Cache-Control':'no-store'})
    async def reference(request):
        access.origin(request);row=authorized_event(request)
        event=service.archive.video_at(row[1],row[2],row[6] or '1') if service.archive else None
        if not event:raise web.HTTPNotFound(text='Video non ancora archiviato o rimosso dalla rotazione. Aggiornare la lista tra poco.')
        result=app['register_archived_event'](row[1],event,plates=True)
        result['offset']=max(0,(datetime.fromisoformat(row[2])-datetime.fromisoformat(event['start'].replace('Z','+00:00'))).total_seconds())
        return web.json_response(result,headers={'Cache-Control':'no-store'})
    async def context(app):
        if service.archive:
            loop=asyncio.get_running_loop()
            def bridge(coro):
                if loop.is_closed():coro.close();return False
                future=asyncio.run_coroutine_threadsafe(coro,loop)
                while True:
                    try:return future.result(timeout=.5)
                    except TimeoutError:
                        if service.live_postprocess.closed or service.archive.stop.is_set():
                            future.cancel();return False
            async def abandon(ident):service.live_postprocess.abandon_sd(ident)
            async def submit(ident,camera,event,path,lease):return service.live_postprocess.submit_sd(ident,camera,event,path,lease)
            service.archive.periodic_sd_admit=lambda ident,camera,event:bridge(service.live_postprocess.admit_sd(ident,camera,event))
            service.archive.periodic_sd_abandon=lambda ident:bridge(abandon(ident))
            service.archive.on_periodic_sd_file=lambda *args:bridge(submit(*args))
        await service.startup()
        task=asyncio.create_task(service.run());replay=asyncio.create_task(service.backfill.run());post=asyncio.create_task(service.live_postprocess.run())
        try:yield
        finally:
            service.live_postprocess.closed=True;post.cancel();await asyncio.gather(post,return_exceptions=True)
            replay.cancel();await asyncio.gather(replay,return_exceptions=True)
            task.cancel();await asyncio.gather(task,return_exceptions=True)
    app.cleanup_ctx.append(context);app.router.add_get('/api/plate-backfill',backfill);app.router.add_post('/api/plate-backfill',backfill);app.router.add_get('/api/plate-config',config);app.router.add_post('/api/plate-config',config);app.router.add_get('/api/plates/{camera}',events);app.router.add_get('/api/plate-events',history);app.router.add_post('/api/plate-events/search',history);app.router.add_post('/api/plate-history/purge',purge);app.router.add_get('/api/plate-events/{event}/frame',frame);app.router.add_get('/api/plate-events/{event}/snapshot',snapshot);app.router.add_post('/api/plate-events/{event}/video',reference)
    return service
