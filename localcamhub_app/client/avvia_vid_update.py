# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Pacchetti locali verificati: Dropbox distribuisce, il PC esegue la propria copia."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime,timedelta

FILES=('avvia_vid.exe','avvia_vid.ini','video-server.crt')


def local_root():
    return Path(os.environ['LOCALAPPDATA'])/'LocalCamHub'/'avvia_vid'


def prepare(source):
    source=Path(source).resolve()
    raw=(source/'avvia_vid.release.json').read_bytes()
    if len(raw)>16384: raise ValueError('Manifest aggiornamento troppo grande.')
    manifest=json.loads(raw.decode('utf-8-sig'))
    if manifest.get('schema')!=1 or set(manifest.get('files',{}))!=set(FILES):
        raise ValueError('Manifest aggiornamento non valido.')
    hashes=manifest['files']
    if any(not isinstance(value,str) or not re.fullmatch('[0-9a-f]{64}',value) for value in hashes.values()):
        raise ValueError('Impronte aggiornamento non valide.')
    release=hashlib.sha256(json.dumps(manifest,sort_keys=True).encode()).hexdigest()[:24]
    versions=local_root()/'versions';versions.mkdir(parents=True,exist_ok=True)
    target=versions/release
    if target.is_dir():
        if all(hashlib.sha256((target/name).read_bytes()).hexdigest()==hashes[name] for name in FILES):
            return target
        raise ValueError('Pacchetto locale alterato: aggiornamento interrotto.')
    incoming=Path(tempfile.mkdtemp(prefix='incoming_',dir=versions))
    try:
        for name in FILES:
            shutil.copyfile(source/name,incoming/name)
            if hashlib.sha256((incoming/name).read_bytes()).hexdigest()!=hashes[name]:
                raise ValueError('Sincronizzazione Dropbox incompleta: '+name)
        from localcamhub_app.client.avvia_vid import read_config, verify_certificate_file
        _,cert,fingerprint=read_config(incoming/'avvia_vid.ini')
        verify_certificate_file(cert,fingerprint)
        incoming.rename(target)
        return target
    finally:
        if incoming.exists(): shutil.rmtree(incoming)


def handoff(target,source,wait_pid=0):
    """Helper senza UI: aspetta la sola istanza corrente, non termina processi."""
    folder=local_root()/'handoff';folder.mkdir(parents=True,exist_ok=True)
    name=uuid.uuid4().hex
    plan=folder/(name+'.json');script=folder/(name+'.ps1')
    args=['--installed','--source-dir',str(Path(source).resolve()),'--config',str(target/'avvia_vid.ini')]
    plan.write_text(json.dumps({'pid':wait_pid,'exe':str(target/'avvia_vid.exe'),
                               'arguments':subprocess.list2cmdline(args),'cwd':str(target)}),encoding='utf-8')
    script.write_text("""param([string]$Plan)
$ErrorActionPreference='Stop'
try {
    $job=Get-Content -Raw -LiteralPath $Plan | ConvertFrom-Json
    if($job.pid -gt 0) {
        $running=Get-Process -Id $job.pid -ErrorAction SilentlyContinue
        if($running){$running.WaitForExit(45000) | Out-Null;if(-not $running.HasExited){throw 'Client precedente ancora attivo'}}
    }
    Start-Process -FilePath $job.exe -ArgumentList $job.arguments -WorkingDirectory $job.cwd -WindowStyle Hidden
} finally {
    Remove-Item -LiteralPath $Plan -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $PSCommandPath -ErrorAction SilentlyContinue
}
""",encoding='utf-8-sig')
    # Il figlio deve uscire dal job onefile: altrimenti il launcher Dropbox rimane bloccato.
    try:
        subprocess.Popen(['powershell.exe','-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass',
                          '-File',str(script),'-Plan',str(plan)],cwd=str(folder),
                         creationflags=subprocess.CREATE_NO_WINDOW|subprocess.CREATE_BREAKAWAY_FROM_JOB,
                         stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    except OSError as exc:
        if exc.winerror!=5: raise
        # Il job onefile puo' negare breakaway. Task utente interattivo, mai Sessione 0.
        script.unlink(missing_ok=True);plan.unlink(missing_ok=True)
        task='LocalCamHubUpdate_'+name
        schedule_interactive(target,args+['--handoff-task',task],task)


def schedule_interactive(target,args,name):
    import pythoncom,win32api,win32con,win32security
    from win32com.client import Dispatch
    token=win32security.OpenProcessToken(win32api.GetCurrentProcess(),win32con.TOKEN_QUERY)
    try: sid=win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token,win32security.TokenUser)[0])
    finally: token.Close()
    pythoncom.CoInitialize()
    service=definition=trigger=action=folder=registered=None
    try:
        service=Dispatch('Schedule.Service');service.Connect()
        definition=service.NewTask(0)
        definition.RegistrationInfo.Description='Passaggio alla copia locale verificata di LocalCamHub'
        definition.Principal.UserId=sid;definition.Principal.LogonType=3;definition.Principal.RunLevel=0
        definition.Settings.ExecutionTimeLimit='PT0S'
        definition.Settings.DisallowStartIfOnBatteries=False;definition.Settings.StopIfGoingOnBatteries=False
        trigger=definition.Triggers.Create(1)
        trigger.StartBoundary=(datetime.now()+timedelta(seconds=12)).strftime('%Y-%m-%dT%H:%M:%S')
        trigger.Repetition.Interval='PT1M';trigger.Repetition.Duration='PT5M';trigger.Repetition.StopAtDurationEnd=False
        action=definition.Actions.Create(0);action.Path=str(target/'avvia_vid.exe')
        action.Arguments=subprocess.list2cmdline(args);action.WorkingDirectory=str(target)
        folder=service.GetFolder('\\');registered=folder.RegisterTaskDefinition(name,definition,6,sid,None,3)
    finally:
        registered=folder=action=trigger=definition=service=None
        pythoncom.CoUninitialize()


def remove_handoff_task(name):
    if not re.fullmatch(r'LocalCamHubUpdate_[0-9a-f]{32}',name):
        raise ValueError('Nome attivita aggiornamento non valido.')
    import pythoncom
    from win32com.client import Dispatch
    pythoncom.CoInitialize();service=folder=None
    try:
        service=Dispatch('Schedule.Service');service.Connect();folder=service.GetFolder('\\')
        folder.DeleteTask(name,0)
    finally:
        folder=service=None;pythoncom.CoUninitialize()


def prune(current):
    versions=(local_root()/'versions').resolve()
    folders=sorted((p for p in versions.iterdir() if p.is_dir() and re.fullmatch('[0-9a-f]{24}',p.name)),
                   key=lambda p:p.stat().st_mtime,reverse=True)
    others=[p for p in folders if p.resolve()!=current.resolve()]
    for path in others[3:]:
        if path.resolve().parent!=versions: raise ValueError('Archivio locale fuori percorso.')
        try: shutil.rmtree(path)
        except OSError: pass


def prepare_update(url,cert,legacy_source=None):
    """Server announcement and authoritative hashes; folder downloads remain optional."""
    from localcamhub_app.client.client_auth import request
    from localcamhub_app.client.client_updates import manifest,resolve_folder,MANIFEST,MAX_EXE
    from urllib.error import HTTPError
    try:announcement=json.loads(request(url,cert,'/api/client-update'))
    except HTTPError as exc:
        if exc.code==404 and legacy_source is not None:return prepare(legacy_source)
        raise
    if not announcement.get('enabled') or not announcement.get('available'):return None
    expected=manifest(json.dumps(announcement['release']).encode())
    release=hashlib.sha256(json.dumps(expected,sort_keys=True).encode()).hexdigest()[:24]
    cached=local_root()/'versions'/release
    if cached.is_dir():
        if cached.is_symlink() or cached.is_junction():raise ValueError('Pacchetto locale non valido.')
        if not all(hashlib.sha256((cached/name).read_bytes()).hexdigest()==expected['files'][name] for name in FILES):raise ValueError('Pacchetto locale alterato.')
        return cached
    if announcement['mode']=='folder':
        source=resolve_folder(announcement['folder'])
        if manifest((source/MANIFEST).read_bytes())!=expected:raise ValueError('Sincronizzazione manifest incompleta.')
        if any((source/name).stat().st_size>(MAX_EXE if name.endswith('.exe') else 65536) for name in FILES):raise ValueError('Pacchetto oltre i limiti.')
        return prepare(source)
    if announcement['mode']!='https':raise ValueError('Canale aggiornamento non valido.')
    downloads=local_root()/'downloads';downloads.mkdir(parents=True,exist_ok=True)
    incoming=Path(tempfile.mkdtemp(prefix='https_',dir=downloads))
    try:
        for name in FILES:
            limit=MAX_EXE if name.endswith('.exe') else 65536
            raw=request(url,cert,'/api/client-package/'+name,limit=limit)
            if hashlib.sha256(raw).hexdigest()!=expected['files'][name]:raise ValueError('Aggiornamento incompleto: riprovare.')
            (incoming/name).write_bytes(raw)
        (incoming/MANIFEST).write_text(json.dumps(expected),encoding='utf8')
        return prepare(incoming)
    finally:
        if incoming.resolve().parent!=downloads.resolve():raise ValueError('Percorso temporaneo non valido.')
        shutil.rmtree(incoming)
