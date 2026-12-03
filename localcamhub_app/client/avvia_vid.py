# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Client webapp video privata Windows. Configurazione e certificato accanto all'exe."""
from __future__ import annotations

import argparse
import configparser
import ctypes
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen

CLIENT_VERSION='2026.10.23.2'


def base_dir():
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def read_config(path):
    cfg = configparser.ConfigParser(interpolation=None)
    if not cfg.read(path, encoding='utf-8-sig'):
        raise ValueError('Configurazione avvia_vid.ini assente: distribuire prima il certificato e la configurazione del server.')
    section = cfg['video']
    url = section['url'].rstrip('/')
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('URL server non valido: richiesto HTTPS senza credenziali o query.')
    fingerprint = re.sub(r'[:\s]', '', section['certificate_sha256']).lower()
    if not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
        raise ValueError('Impronta SHA256 del certificato non valida.')
    cert_path = (path.parent / section.get('certificate', 'video-server.crt')).resolve()
    if cert_path.parent != path.parent.resolve():
        raise ValueError('Il certificato deve essere accanto alla configurazione.')
    return url, cert_path, fingerprint


def verify_certificate_file(path, expected):
    pem = path.read_text(encoding='ascii')
    if pem.count('-----BEGIN CERTIFICATE-----') != 1 or 'PRIVATE KEY' in pem:
        raise ValueError('Richiesto un singolo certificato pubblico, senza chiavi private.')
    der = ssl.PEM_cert_to_DER_cert(pem)
    if hashlib.sha256(der).hexdigest() != expected:
        raise ValueError('Impronta del certificato diversa dalla configurazione. Importazione rifiutata.')
    return der


def verify_endpoint(url, cert_path):
    # Verifica catena, scadenza e hostname/IP. Non si ignorano errori TLS.
    context = ssl.create_default_context(cafile=str(cert_path))
    parsed = urlsplit(url)
    with socket.create_connection((parsed.hostname, parsed.port or 443), timeout=15) as raw:
        with context.wrap_socket(raw, server_hostname=parsed.hostname) as tls:
            if tls.getpeercert(binary_form=True) != ssl.PEM_cert_to_DER_cert(cert_path.read_text('ascii')):
                raise ValueError('Il server non presenta il certificato distribuito.')
    with urlopen(url + '/health.txt', context=context, timeout=15) as response:
        if response.read(256).decode('ascii').strip() != 'LOCALCAMHUB_V1':
            raise ValueError('Pagina video non riconosciuta: distribuzione client interrotta.')
    with urlopen(url + '/api/status', context=context, timeout=15) as response:
        data=json.load(response)
        if data.get('service')!='LOCALCAMHUB_V1' or not data.get('ready'):
            raise ValueError('Motore video non disponibile sul server.')


def ensure_certificate(path, der):
    # Singolo leaf verificato, nell'archivio certificati gestiti del solo utente.
    from localcamhub_app.shared.video_certificate import user_has_certificate, register_user_certificate
    if user_has_certificate(der):
        return False
    register_user_certificate(der)
    return True


def acquire_mutex():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, 'Local\\LocalCamHubAvviaVid')
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle(handle)
        return None
    return handle


def add_to_startup(config_path):
    import pythoncom
    from win32com.client import Dispatch
    from win32com.shell import shell, shellcon
    pythoncom.CoInitialize()
    try:
        shortcut = Dispatch('WScript.Shell').CreateShortcut(
            str(Path(shell.SHGetFolderPath(0, shellcon.CSIDL_STARTUP, None, 0)) / 'LocalCamHub.lnk'))
        executable = Path(sys.executable).resolve()
        args = ['--config', str(config_path), '--startup-delay', '120']
        if UPDATE_SOURCE is not None:
            args += ['--installed','--source-dir',str(UPDATE_SOURCE)]
        if not getattr(sys, 'frozen', False):
            args.insert(0, str(base_dir() / 'avvia_vid.py'))
        shortcut.TargetPath = str(executable)
        shortcut.Arguments = subprocess.list2cmdline(args)
        shortcut.WorkingDirectory = str(base_dir())
        shortcut.WindowStyle = 7
        shortcut.Description = 'LocalCamHub: webcam solo video, servizio locale'
        shortcut.Save()
    finally:
        shortcut=None
        pythoncom.CoUninitialize()


NO_AUDIO_JS = r"""
(() => {
  if (!navigator.mediaDevices || window.__ngNoAudio) return;
  window.__ngNoAudio = true;
  const gum = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = constraints => {
    const audioAllowed = window.ngAudioAllowed === true && window.ngAudioChoice === true;
    if (!constraints || (!constraints.video && !(constraints.audio && audioAllowed)))
      return Promise.reject(new DOMException('Audio disabilitato', 'NotAllowedError'));
    return gum({...constraints, audio:audioAllowed ? constraints.audio : false});
  };
  const enumerate = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
  navigator.mediaDevices.enumerateDevices = async () =>
    (await enumerate()).filter(device => device.kind !== 'audioinput' || window.ngAudioChoice === true);
})();
"""

UPDATE_SOURCE=None
ACTIVE_CONFIG=None


def start_browser(url, name):
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    options = Options()
    options.add_experimental_option('prefs', {
        'profile.default_content_setting_values.media_stream_camera': 1,
        # La pagina richiede il microfono solo dopo consenso server E click client.
        'profile.default_content_setting_values.media_stream_mic': 1,
        'profile.default_content_setting_values.geolocation': 2,
    })
    # Profilo locale dedicato, non sincronizzato in Dropbox; nessun bypass TLS/media.
    profile = Path(os.environ['LOCALAPPDATA']) / 'LocalCamHub' / 'avvia_vid' / 'chrome'
    options.add_argument('--user-data-dir=' + str(profile))
    options.add_argument('--mute-audio')
    options.add_argument('--disable-background-timer-throttling')
    options.add_argument('--autoplay-policy=no-user-gesture-required')
    driver = webdriver.Chrome(options=options)
    try:
        driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {'source': NO_AUDIO_JS})
        driver.get(url+'/health.txt')
        from localcamhub_app.client.client_auth import enroll
        _,certificate,_=read_config(ACTIVE_CONFIG)
        enroll(driver,url,certificate,name)
        driver.get(url + '/video.html?' + urlencode({'mode': 'camera', 'name': name}))
        # La riunione resta visibile anche quando la webcam non e' disponibile.
        return driver
    except BaseException:
        driver.quit()
        raise


def check_state(driver):
    state = driver.execute_script('return window.lchVideoState || null')
    if not state:
        raise RuntimeError('Pagina video non caricata.')
    if state.get('exitRequested'):
        return state
    if state.get('accessState') in ('pending','rejected','blocked','login_required','disconnected','expired','unregistered','unavailable','offline'):
        return state
    if state.get('error'):
        raise RuntimeError('Sessione video: ' + state['error'])
    if state.get('audioMuted') is False and not (state.get('audioAllowed') and state.get('audioChoice')):
        raise RuntimeError('Stato audio inatteso: chiusura della sessione.')
    starting=state.get('accessConnectingAt')
    if not state.get('joined') and state.get('accessState')=='allowed' and type(starting) in (int,float) and 0<=time.time()*1000-starting<90000:
        return state
    if not state.get('joined') or (state.get('videoMuted') is not False and state.get('cameraChoice') is not False):
        raise RuntimeError('Webcam non connessa o non attiva.')
    return state


def main():
    global UPDATE_SOURCE,ACTIVE_CONFIG
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=base_dir() / 'avvia_vid.ini')
    parser.add_argument('--check-config', action='store_true')
    parser.add_argument('--check-server', action='store_true')
    parser.add_argument('--installed', action='store_true',help=argparse.SUPPRESS)
    parser.add_argument('--source-dir', type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--handoff-task',default='',help=argparse.SUPPRESS)
    parser.add_argument('--startup-delay',type=int,default=0,help=argparse.SUPPRESS)
    parser.add_argument('--pilot-seconds', type=int, default=0,
                        help='Prova temporanea della webcam senza modificare Startup; massimo 600 secondi.')
    args = parser.parse_args()
    if not 0<=args.startup_delay<=600:
        raise ValueError('Attesa di avvio non valida.')
    if getattr(sys,'frozen',False) and not (args.check_config or args.check_server or args.pilot_seconds):
        from localcamhub_app.client import avvia_vid_update
        UPDATE_SOURCE=(args.source_dir or base_dir()).resolve()
        if not args.installed:
            target=avvia_vid_update.prepare(UPDATE_SOURCE)
            avvia_vid_update.handoff(target,UPDATE_SOURCE)
            return 0
    ACTIVE_CONFIG=args.config.resolve()
    url, cert, expected = read_config(ACTIVE_CONFIG)
    der = verify_certificate_file(cert, expected)
    if args.check_config:
        print('Configurazione e impronta certificato OK; nessuna modifica al PC.')
        return 0
    if args.check_server:
        verify_endpoint(url, cert)
        print('TLS, pagina video e motore WebRTC OK; nessuna modifica al PC.')
        return 0
    if os.name != 'nt':
        raise RuntimeError('Client previsto per Windows.')
    mutex = acquire_mutex()
    if mutex is None:
        return 0
    if args.handoff_task:
        from localcamhub_app.client import avvia_vid_update
        avvia_vid_update.remove_handoff_task(args.handoff_task)
    logging.basicConfig(level=logging.INFO)
    log=logging.getLogger('avvia_vid')
    log.info('Client video %s: copia locale, audio spento per default.',CLIENT_VERSION)
    driver = None
    open_requested=threading.Event()
    quit_requested=threading.Event()
    icon=None
    startup_ready=time.monotonic()+args.startup_delay
    if not args.pilot_seconds:
        import pystray
        from PIL import Image
        image_path=Path(getattr(sys,'_MEIPASS',base_dir()))/'assets/logo.png'
        if not image_path.exists(): image_path=base_dir()/'site/logo.png'
        if not image_path.exists():image_path=Path(sys.prefix)/'share'/'localcamhub'/'site'/'logo.png'
        image=Image.open(image_path).convert('RGBA');image.thumbnail((64,64))
        def open_controls(icon,item): open_requested.set()
        def show_status(icon,item):
            remaining=max(0,int(startup_ready-time.monotonic()))
            icon.notify(('Avvio fra '+str(remaining)+' secondi.' if remaining else 'Apri i controlli per webcam, microfono e postazioni. Audio spento per default.')+' Versione '+CLIENT_VERSION,'LocalCamHub')
        def close_client(icon,item): quit_requested.set()
        icon=pystray.Icon('LocalCamHubClient',image,'LocalCamHub — '+socket.gethostname(),
            menu=pystray.Menu(pystray.MenuItem('Apri controlli webcam',open_controls,default=True),
                             pystray.MenuItem('Stato',show_status),pystray.MenuItem('Esci',close_client)))
        icon.run_detached()
    def wait(seconds):
        deadline=time.monotonic()+seconds
        last_exit_check=0
        while time.monotonic()<deadline:
            if quit_requested.is_set(): raise KeyboardInterrupt
            if driver and time.monotonic()-last_exit_check>=1:
                last_exit_check=time.monotonic()
                try:
                    if driver.execute_script('return !!(window.lchVideoState && window.lchVideoState.exitRequested)'):
                        raise KeyboardInterrupt
                except Exception:
                    pass
            if open_requested.is_set() and driver:
                open_requested.clear()
                try:
                    window=driver.execute_cdp_cmd('Browser.getWindowForTarget',{})
                    driver.execute_cdp_cmd('Browser.setWindowBounds',{'windowId':window['windowId'],'bounds':{'windowState':'normal'}})
                    driver.set_window_rect(width=1100,height=800)
                    driver.switch_to.window(driver.current_window_handle)
                except Exception: log.warning('Controlli momentaneamente non disponibili; riprovare dall’icona.')
            quit_requested.wait(min(0.25,max(0,deadline-time.monotonic())))
    try:
        if not args.pilot_seconds:
            add_to_startup(args.config.resolve())
            if UPDATE_SOURCE is not None:
                avvia_vid_update.prune(base_dir())
        if args.startup_delay:
            log.info('Avvio automatico: attesa di %s secondi per i componenti del PC.',args.startup_delay)
            wait(args.startup_delay)
        pilot_deadline=time.monotonic()+min(max(args.pilot_seconds,0),600)
        last_update=0
        def update_if_ready():
            nonlocal last_update
            if UPDATE_SOURCE is None or time.monotonic()-last_update<60: return False
            last_update=time.monotonic()
            try:
                target=avvia_vid_update.prepare_update(url,cert,UPDATE_SOURCE)
                if target is not None and target!=base_dir():
                    next_url,next_cert,_=read_config(target/'avvia_vid.ini')
                    verify_endpoint(next_url,next_cert)
                    log.info('Nuova versione verificata: aggiornamento della copia locale.')
                    avvia_vid_update.handoff(target,UPDATE_SOURCE,os.getpid())
                    return True
            except (OSError,ValueError) as exc:
                log.warning('Aggiornamento rimandato: %s',str(exc).splitlines()[0])
            return False
        backoff = 10
        while True:
            try:
                if update_if_ready(): return 0
                verify_endpoint(url, cert)
                if ensure_certificate(cert, der):
                    log.info('Certificato verificato e registrato per l’utente corrente.')
                driver = start_browser(url, socket.gethostname())
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    state = driver.execute_script('return window.lchVideoState || null')
                    if state and state.get('error'):
                        raise RuntimeError('Sessione video: ' + state['error'])
                    if state and state.get('exitRequested'):
                        return 0
                    if state and (state.get('joined') or state.get('accessState') in ('pending','rejected','blocked','login_required','disconnected','expired','unregistered','unavailable','offline')):
                        break
                    wait(3)
                check_state(driver)
                log.info('Riunione aperta; webcam disponibile=%s, audio spento per default.',state.get('cameraChoice') is True)
                backoff = 10
                last_heartbeat = time.monotonic()
                while True:
                    wait(10)
                    if driver.execute_script('return window.lchVideoState && window.lchVideoState.exitRequested'):
                        return 0
                    state=check_state(driver)
                    if driver.execute_script('return !!(window.lchAccess && window.lchAccess.current && window.lchAccess.current.web_login_required)'):
                        from localcamhub_app.client.client_auth import enroll
                        enroll(driver,url,cert,socket.gethostname())
                    if update_if_ready(): return 0
                    if args.pilot_seconds and time.monotonic()>=pilot_deadline:
                        if state.get('audioTracks')!=0 or state.get('framesSent',0)<1:
                            raise RuntimeError('Prova pilota senza fotogrammi video o con audio inatteso.')
                        log.info('Prova pilota OK: fotogrammi=%s, audioTracks=0, %sx%s, fps=%s',
                                 state['framesSent'],state.get('width'),state.get('height'),state.get('fps'))
                        return 0
                    if time.monotonic() - last_heartbeat > 300:
                        log.info('Webcam connessa; audio attivo=%s.',state.get('audioMuted') is False)
                        last_heartbeat = time.monotonic()
            except KeyboardInterrupt:
                return 0
            except Exception as exc:
                log.warning('Ricollegamento tra %ss: %s', backoff, type(exc).__name__ + ': ' + str(exc).splitlines()[0])
                if args.pilot_seconds and time.monotonic()>=pilot_deadline:
                    return 1
            finally:
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    driver = None
            wait(backoff)
            backoff = min(backoff * 2, 120)
    except KeyboardInterrupt:
        # Esci durante il backoff e' una chiusura normale, non un errore onefile.
        return 0
    finally:
        if icon: icon.stop()
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle(mutex)


def launch():
    try:
        return main()
    except Exception as exc:
        # Build senza console: rendere visibile una configurazione mancante.
        message = type(exc).__name__ + ': ' + str(exc)
        if os.name == 'nt' and getattr(sys, 'frozen', False) and not any(flag in sys.argv for flag in ('--check-config','--check-server')):
            ctypes.windll.user32.MessageBoxW(None, message, 'avvia_vid - configurazione', 0x10)
        else:
            print(message, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(launch())
