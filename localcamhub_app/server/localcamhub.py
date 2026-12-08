# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Standalone Windows host for LocalCamHub; no corporate deployer required."""
from __future__ import annotations
import argparse,asyncio,ipaddress,json,logging,os,signal,subprocess,sys,threading,time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from localcamhub_app.server import video_server as video
from localcamhub_app.server import video_engine
from localcamhub_app.server import access_registry
from localcamhub_app.cameras import camera_backend
from localcamhub_app.server import phone_ca

def validate_network(host,network=None):
    address=ipaddress.IPv4Address(host)
    if not address.is_private or address.is_unspecified or address.is_multicast:
        raise ValueError('Use a private LAN address or 127.0.0.1.')
    if not network:
        if not address.is_loopback:raise ValueError('Specify the actual LAN subnet with --network.')
        network='127.0.0.0/8'
    subnet=ipaddress.IPv4Network(network,strict=False)
    if address not in subnet or not subnet.is_private:raise ValueError('The private subnet must contain the server address.')
    return str(address),str(subnet)

def initialize(data,host,network=None,port=9443,rtc_port=8189,webrtc_port=8889,api_port=9997,rtsp_port=18554):
    address,network=validate_network(host,network)
    if not 1024<=port<=65535 or not 1024<=rtc_port<=65535:raise ValueError('Ports must be between 1024 and 65535.')
    video_engine.ports(dict(port=port,rtc_port=rtc_port,webrtc_port=webrtc_port,api_port=api_port,rtsp_port=rtsp_port))
    config=video.init_config(address,data,network=network,port=port,rtc_port=rtc_port,webrtc_port=webrtc_port,api_port=api_port,rtsp_port=rtsp_port)
    if any(config.get(k)!=v for k,v in {'lan_network':network,'port':port,'rtc_port':rtc_port,'webrtc_port':webrtc_port,'api_port':api_port,'rtsp_port':rtsp_port}.items()):
        raise ValueError('An existing installation has different settings; refusing an implicit migration.')
    camera_file=data/'ip_cameras.ini';camera_file.touch(exist_ok=True);video.protect_private_key(camera_file)
    registry=data/'access_registry.json'
    if not registry.exists():
        store=access_registry.Registry(registry,video.protect_private_key)
        store.administer({'action':'settings','revision':store.data['revision'],'mode':'manual','require_login':False,'acl':access_registry.DEFAULT_ACL})
    return config

def phone_context(data,config):
    """Porta per i telefoni (facoltativa): certificato firmato dalla CA locale; server.crt resta ai PC.
    Un problema qui non ferma il gateway: errore nel log e niente seconda porta."""
    if config.get('phone_port') is None:return None
    try:
        phone_ca.check_port(config,config['phone_port'])
        if not phone_ca.available(data):raise phone_ca.CAError('CA locale assente: eseguire localcamhub.py phone-ca.')
        phone_ca.ensure_leaf(data,config,video.protect_private_key)
        return phone_ca.server_context(data)
    except (OSError,ValueError) as exc:
        video.LOG.error('Porta HTTPS per i telefoni non avviata: %s',exc)
        return None

async def serve(data,open_browser=False,tray=True):
    if sys.platform!='win32':raise RuntimeError('The server currently supports Windows. Browser clients can use other operating systems.')
    config=json.loads((data/'server.json').read_text('utf-8-sig'))
    validate_network(config['ip'],config['lan_network'])
    config.update(video_engine.ports(config));video_engine.write_config(data,config)
    engine=data/'mediamtx.exe'
    if not engine.is_file():raise RuntimeError('Install a verified MediaMTX executable in the data directory; see README.md.')
    import ssl
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.minimum_version=ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(data/'server.crt',data/'server.key')
    phone=phone_context(data,config)
    os.environ['LOCALCAMHUB_SDK_DIR']=str(data/'sdk')
    if camera_backend.configure(config)=='sdk':
        from localcamhub_app.cameras import sd_recordings_sdk
        if not sd_recordings_sdk.installed(data/'sdk'):
            raise RuntimeError('hikvision_backend is "sdk": install the official HCNetSDK in the data folder sdk/ or set it back to "native"; see README.md.')
    app=video.make_app(config,base=data)
    runner=video.web.AppRunner(app);await runner.setup()
    engine=video_engine.Engine(data,video.LOG,video.ip_cameras.redact_log)
    stop=asyncio.Event();loop=asyncio.get_running_loop()
    previous={};icon=None
    for sig in (signal.SIGINT,signal.SIGTERM):
        previous[sig]=signal.signal(sig,lambda *_:loop.call_soon_threadsafe(stop.set))
    try:
        try:app['access_service'].server_identity()
        except (OSError,ValueError,TypeError):video.LOG.error('Profilo PC server non inizializzato: controllare il file identita protetto.')
        await video.web.TCPSite(runner,config['ip'],config['port'],ssl_context=context).start()
        if phone:
            # Porta occupata: il gateway resta attivo per i PC, l'errore va nel log.
            try:
                await video.web.TCPSite(runner,config['ip'],config['phone_port'],ssl_context=phone).start()
                print(f"LocalCamHub phones: https://{config['ip']}:{config['phone_port']}/video.html",flush=True)
            except OSError as exc:
                video.LOG.error('Porta HTTPS per i telefoni non avviata: %s',exc);phone=None
        renew_at=time.monotonic()+6*3600
        if open_browser:
            import webbrowser
            webbrowser.open(await app['access_service'].server_page())
        print(f"LocalCamHub: https://{config['ip']}:{config['port']}/video.html",flush=True)
        if tray:
            from localcamhub_app.server import server_tray
            icon=server_tray.ServerTray(loop,app,data,f"https://{config['ip']}:{config['port']}/video.html",stop)
            if not icon.start():icon=None
        while not stop.is_set():
            if icon:icon.refresh()
            try:await video_engine.refresh_network(app,data,config)
            except (OSError,ValueError):video.LOG.error('Configurazione porte non valida: mantenute le porte attive.')
            requested=app['engine_restart'].is_set()
            if requested:app['engine_restart'].clear()
            if await engine.step(requested):video_engine.reset_sessions(app)
            if phone and time.monotonic()>=renew_at:
                renew_at=time.monotonic()+6*3600
                try:
                    if phone_ca.ensure_leaf(data,config,video.protect_private_key):phone_ca.load_chain(phone,data)
                except (OSError,ValueError) as exc:video.LOG.error('Rinnovo certificato telefoni non riuscito: %s',exc)
            try:await asyncio.wait_for(stop.wait(),timeout=3)
            except asyncio.TimeoutError:pass
    finally:
        if icon:icon.close()
        try:await runner.cleanup()
        finally:await engine.close()
        for sig,handler in previous.items():signal.signal(sig,handler)

def main(argv=None):
    parser=argparse.ArgumentParser(description='LocalCamHub: private LAN cameras and browser webcams')
    parser.add_argument('--data-dir',type=Path,default=Path(os.environ.get('LOCALCAMHUB_DATA_DIR','data')))
    commands=parser.add_subparsers(dest='command',required=True)
    init=commands.add_parser('init',help='Create a new private local installation without downloading software')
    init.add_argument('--host',default='127.0.0.1');init.add_argument('--network')
    init.add_argument('--port',type=int,default=9443);init.add_argument('--rtc-port',type=int,default=8189)
    init.add_argument('--webrtc-port',type=int,default=8889);init.add_argument('--api-port',type=int,default=9997);init.add_argument('--rtsp-port',type=int,default=18554)
    serve_command=commands.add_parser('serve',help='Run the Windows server in the foreground')
    serve_command.add_argument('--open-browser',action='store_true',help='Open the server page with its stable PC identity')
    serve_command.add_argument('--no-tray',action='store_true',help='Do not show the server icon in the Windows notification area (e.g. when run as a service)')
    commands.add_parser('check',help='Check installation files without contacting cameras')
    phones=commands.add_parser('phone-ca',help='Prepare the local CA and the HTTPS port for phones; server.crt for PCs is unchanged')
    phones.add_argument('--port',type=int,default=phone_ca.DEFAULT_PORT)
    args=parser.parse_args(argv);data=args.data_dir.resolve()
    try:
        if args.command=='init':
            initialize(data,args.host,args.network,args.port,args.rtc_port,args.webrtc_port,args.api_port,args.rtsp_port)
            print('Installation initialized. Protect the data directory; trust only server.crt on clients. Never share server.key.')
        elif args.command=='check':
            missing=[name for name in ['server.json','server.crt','server.key','mediamtx.yml','mediamtx.exe'] if not (data/name).is_file()]
            if (data/'server.json').is_file() and json.loads((data/'server.json').read_text('utf-8-sig')).get('phone_port') is not None:
                missing+=[name for name in [phone_ca.CA_CERT,phone_ca.CA_KEY] if not (data/name).is_file()]
            if missing:raise ValueError('Missing installation files: '+', '.join(missing))
            backend=camera_backend.validate(json.loads((data/'server.json').read_text('utf-8-sig')).get('hikvision_backend'))
            if backend=='sdk':
                from localcamhub_app.cameras import sd_recordings_sdk
                if not sd_recordings_sdk.installed(data/'sdk'):raise ValueError('hikvision_backend is "sdk" but the official SDK is missing from sdk/.')
            print('Required files present. Hikvision backend: '+backend+'. Optional: ffmpeg.exe, ffprobe.exe'+(' and the official SDK in sdk/ (only for hikvision_backend "sdk").' if backend=='native' else '.'))
        elif args.command=='phone-ca':
            created,info=phone_ca.enable(data,args.port,video.protect_private_key)
            print(('Local phone CA created.' if created else 'Local phone CA already present; kept unchanged.'),
                  'Phone address after restart:',info['url'],
                  '| CA certificate:',info['download'],'| SHA-256:',info['sha256'],
                  '| Allow TCP',info['port'],'deliberately in the host firewall. Never share phone-ca.key or phone.key.')
        else:
            folder=data/'log';folder.mkdir(exist_ok=True)
            handler=RotatingFileHandler(folder/'localcamhub.log',maxBytes=5*1024*1024,backupCount=3,encoding='utf-8')
            video.LOG.addHandler(handler);video.LOG.setLevel(logging.INFO)
            asyncio.run(serve(data,open_browser=args.open_browser,tray=not args.no_tray))
    except (OSError,ValueError,RuntimeError) as exc:parser.error(str(exc))
    return 0
if __name__=='__main__':raise SystemExit(main())
