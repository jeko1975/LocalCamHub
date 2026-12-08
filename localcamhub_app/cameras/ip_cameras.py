# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Telecamere LAN: INI riservato, prova RTSP e sorgenti MediaMTX su richiesta."""
from __future__ import annotations
import asyncio
import base64
import configparser
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import uuid
from urllib.parse import quote
from urllib.request import parse_http_list, parse_keqv_list

PREFIX = 'cam-ip-'
ID_RE = re.compile(r'^[a-z0-9_-]{1,48}$')
FIELDS = ('label', 'host', 'port', 'username', 'password', 'paths', 'enabled', 'model', 'note', 'mode', 'provider', 'onvif_port',
          'tls_sha256')
# Campi che vivono solo nell'ini: mai restituiti dalle API, mai scritti dal pannello.
# tls_sha256 = impronta SHA-256 del certificato TLS (porta 8443) fissata dal proprietario,
# letta da camera_native_session_tls.SessionTls e da tools/session_tls_check.py.
INI_ONLY = ('tls_sha256',)
_SHA256_RE = re.compile(r'[0-9a-f]{64}')


def normalize_tls_sha256(value):
    """'' oppure 64 esadecimali minuscoli; accetta anche AA:BB:... (32 coppie)."""
    text = str(value or '').strip().lower()
    if not text:
        return ''
    if ':' in text:
        parts = text.split(':')
        if len(parts) != 32 or any(len(part) != 2 for part in parts):
            text = ''
        else:
            text = ''.join(parts)
    if not _SHA256_RE.fullmatch(text):
        raise ValueError('Impronta del certificato TLS (tls_sha256) non valida: servono 64 caratteri esadecimali, '
                         'eventualmente a coppie separate da due punti.')
    return text


def normalize(row, network, server_ip=''):
    result = {key: str(row.get(key, '')).strip() for key in FIELDS}
    result['password'] = str(row.get('password', ''))
    if any('\n' in value or '\r' in value or '\x00' in value for value in result.values()):
        raise ValueError('I campi devono contenere una sola riga.')
    if not result['label'] or len(result['label']) > 100:
        raise ValueError('Inserire un nome entro 100 caratteri.')
    result['provider'] = result['provider'] or 'hikvision'
    if result['provider'] not in ('hikvision','tapo','generic'):raise ValueError('Tipo telecamera non valido.')
    result['onvif_port'] = result['onvif_port'] or ('2020' if result['provider']=='tapo' else '80')
    try:
        if not 1<=int(result['onvif_port'])<=65535:raise ValueError()
    except ValueError:raise ValueError('Porta ONVIF non valida.') from None
    result['mode'] = result['mode'] or 'compatible'
    if result['mode'] not in ('compatible','direct'): raise ValueError('Modalità video non valida.')
    result['port'] = result['port'] or '554'
    try:
        if not 1 <= int(result['port']) <= 65535: raise ValueError()
        if result['host']:
            ip = ipaddress.IPv4Address(result['host'])
            net = ipaddress.IPv4Network(network)
            if ip not in net or ip in (net.network_address, net.broadcast_address) or ip.is_loopback or str(ip) == server_ip:
                raise ValueError()
    except ValueError:
        raise ValueError('Indirizzo IPv4 nella LAN del server o porta non validi.') from None
    paths = [p.strip() for p in (result['paths'] or ('/stream1' if result['provider']=='tapo' else '/ch1/main')).split(',')]
    if not 1 <= len(paths) <= 4 or len(set(paths)) != len(paths):
        raise ValueError('Specificare da uno a quattro percorsi diversi, separati da virgole.')
    if any(not re.fullmatch(r'/[A-Za-z0-9_./?=&%+-]{1,180}', p) or '..' in p for p in paths):
        raise ValueError('Percorso video non valido.')
    result['paths'] = ', '.join(paths)
    enabled = row.get('enabled', False)
    result['enabled'] = enabled is True or str(enabled).lower() in ('true', 'yes', '1', 'on')
    if any(len(result[k]) > 256 for k in ('username', 'password', 'model', 'note')):
        raise ValueError('Campo troppo lungo.')
    result['tls_sha256'] = normalize_tls_sha256(result['tls_sha256'])
    return result


def load(path, network, server_ip=''):
    parser = configparser.ConfigParser(interpolation=None)
    if not Path(path).exists(): return {}
    with Path(path).open(encoding='utf-8-sig') as source: parser.read_file(source)
    rows = {}
    for section in parser.sections():
        if not section.startswith('camera:'): continue
        key = section[7:]
        if not ID_RE.fullmatch(key): raise ValueError('Identificativo telecamera non valido.')
        rows[key] = normalize(dict(parser[section]), network, server_ip)
    if sum(len(row['paths'].split(',')) for row in rows.values()) > 64:
        raise ValueError('Limite di 64 canali IP raggiunto.')
    return rows


def save(path, rows, protect):
    path = Path(path)
    parser = configparser.ConfigParser(interpolation=None)
    parser['ip_cameras'] = {'version': '1'}
    for key, row in rows.items():
        parser['camera:' + key] = {k: str(row[k]).lower() if k == 'enabled' else row.get(k,'hikvision' if k=='provider' else '80' if k=='onvif_port' else '') for k in FIELDS
                                   if k not in INI_ONLY or row.get(k)}
    # DACL prima del contenuto; sostituzione atomica, mai copie di backup in chiaro.
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.touch(exist_ok=False)
        protect(temp)
        with temp.open('w', encoding='utf-8-sig', newline='\n') as output: parser.write(output)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def capabilities(row):
    legacy=row.get('provider','hikvision')=='hikvision'
    return {'live':True,'continuous_recording':True,'onvif_ptz':'detect',
            'internal_settings':legacy,'sd_events':legacy}


def public(key, row):
    return {'id': key, **{k: v for k, v in row.items() if k != 'password' and k not in INI_ONLY}, 'has_password': bool(row['password']), 'capabilities':capabilities(row)}


def channels(rows):
    result = {}
    for key, row in rows.items():
        paths = [p.strip() for p in row['paths'].split(',')]
        for index, path in enumerate(paths, 1):
            name = PREFIX + key + '-' + str(index)
            result[name] = {'row': row, 'path': path,
                            'label': row['label'] + (' · obiettivo ' + str(index) if len(paths) > 1 else '')}
    return result


def connectable(channel):
    row = channel['row']
    return bool(row['enabled'] and row['host'] and row['username'] and row['password'])


def source_url(channel):
    row = channel['row']
    return 'rtsp://' + quote(row['username'], safe='') + ':' + quote(row['password'], safe='') + '@' + row['host'] + ':' + row['port'] + channel['path']


def redact_log(line):
    return re.sub(r'(?i)(rtsps?://)[^\s]*@', r'\1[credenziali]@', line)


async def describe(row, path):
    """Una sola credenziale esplicita, una challenge; nessuna ricerca di password."""
    writer = None
    try:
        async with asyncio.timeout(8):
            reader, writer = await asyncio.open_connection(row['host'], int(row['port']))
            uri = 'rtsp://' + row['host'] + ':' + row['port'] + path
            async def request(auth='', seq=1):
                data = f'DESCRIBE {uri} RTSP/1.0\r\nCSeq: {seq}\r\nAccept: application/sdp\r\n'
                if auth: data += 'Authorization: ' + auth + '\r\n'
                writer.write((data + '\r\n').encode()); await writer.drain()
                header = await reader.readuntil(b'\r\n\r\n')
                lines = header.decode('latin1').split('\r\n')
                status = int(lines[0].split()[1])
                headers = dict((k.lower(), v.strip()) for k, v in (s.split(':', 1) for s in lines[1:] if ':' in s))
                # Several WWW-Authenticate lines (Tapo sends Basic, then Digest): always prefer Digest.
                headers['_challenges'] = [s.split(':', 1)[1].strip() for s in lines[1:] if s.lower().startswith('www-authenticate:')]
                length = int(headers.get('content-length', '0'))
                if not 0 <= length <= 128000: raise ValueError()
                return status, headers, await reader.readexactly(length)
            status, headers, body = await request()
            if status == 401:
                challenges = headers.get('_challenges', [])
                challenge = next((c for c in challenges if c.lower().startswith('digest ')), challenges[0] if challenges else '')
                if challenge.lower().startswith('digest '):
                    params = parse_keqv_list(parse_http_list(challenge[7:]))
                    algorithm = params.get('algorithm', 'MD5').upper()
                    if algorithm not in ('MD5', 'SHA-256'): return {'ok': False, 'message': 'Autenticazione RTSP non supportata.'}
                    digest = hashlib.md5 if algorithm == 'MD5' else hashlib.sha256
                    h = lambda text: digest(text.encode()).hexdigest()
                    realm, nonce = params['realm'], params['nonce']
                    ha1 = h(row['username'] + ':' + realm + ':' + row['password'])
                    ha2 = h('DESCRIBE:' + uri)
                    cnonce = uuid.uuid4().hex
                    qop = params.get('qop', '')
                    if qop and 'auth' not in qop.split(','): return {'ok': False, 'message': 'Autenticazione RTSP non supportata.'}
                    response = h(ha1 + ':' + nonce + (':00000001:' + cnonce + ':auth' if qop else '') + ':' + ha2)
                    auth = 'Digest ' + ', '.join(k + '="' + v.replace('"', '\\"') + '"' for k, v in {
                        'username': row['username'], 'realm': realm, 'nonce': nonce, 'uri': uri, 'response': response}.items())
                    # Echo the algorithm only when the camera named it, as FFmpeg does: strict RTSP servers may reject an unrequested one.
                    if 'algorithm' in params: auth += ', algorithm=' + params['algorithm']
                    if qop: auth += ', qop=auth, nc=00000001, cnonce="' + cnonce + '"'
                    if 'opaque' in params: auth += ', opaque="' + params['opaque'].replace('"', '\\"') + '"'
                elif challenge.lower().startswith('basic '):
                    auth = 'Basic ' + base64.b64encode((row['username'] + ':' + row['password']).encode()).decode()
                else: return {'ok': False, 'message': 'Autenticazione RTSP non supportata.'}
                status, headers, body = await request(auth, 2)
            if status != 200:
                return {'ok': False, 'message': 'Credenziali rifiutate.' if status in (401, 403) else 'Percorso video non disponibile (RTSP ' + str(status) + ').'}
            text = body.decode('utf-8', errors='replace')
            codecs = list(dict.fromkeys(re.findall(r'(?im)^a=rtpmap:\d+ (H264|H265|HEVC|JPEG)/', text)))
            if 'm=video ' not in text: return {'ok': False, 'message': 'Nessun flusso video nel percorso.'}
            return {'ok': True, 'codecs': codecs, 'message': 'Accesso RTSP confermato' + (' · ' + ', '.join(codecs) if codecs else '') + '. La visualizzazione va verificata nel browser.'}
    except (OSError, TimeoutError, ValueError, KeyError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        return {'ok': False, 'message': 'Telecamera non raggiungibile o servizio RTSP non disponibile.'}
    finally:
        if writer:
            writer.close()
            try: await writer.wait_closed()
            except OSError: pass


async def probe(row):
    if not row['host'] or not row['username'] or not row['password']:
        return {'ok': False, 'message': 'Completare indirizzo, utente e password.'}
    results = []
    for path in row['paths'].split(','):
        result = await describe(row, path.strip())
        results.append({'path': path.strip(), **result})
        if not result['ok'] and 'Credenziali' in result['message']: break
    return {'ok': all(r['ok'] for r in results) and len(results) == len(row['paths'].split(',')), 'results': results,
            'message': ' · '.join(r['message'] for r in results)}
