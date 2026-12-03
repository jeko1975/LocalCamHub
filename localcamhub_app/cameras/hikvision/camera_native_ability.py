# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Capacita' XML native (comando 0x11000) con lo stesso esito del percorso SDK.

camera_control.ability() con l'SDK restituisce l'albero XML, oppure
Element('unavailable') per risposta non leggibile o per i codici 17/23/1000;
gli altri errori diventano RecordingError con messaggio fisso. Questo modulo
riproduce quegli esiti sul protocollo nativo, cosi' che schema() costruisca
gli stessi campi, vincoli e opzioni. Nessuna libreria proprietaria.

Differenze volute rispetto all'SDK: radice XML obbligatoriamente uguale a quella
richiesta, DTD/entita' rifiutate, limite di 1 MiB, solo le tre richieste usate
da camera_control.
"""
import re
import struct
from xml.etree import ElementTree as ET
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.hikvision import camera_native_errors as errors

ABILITY_COMMAND=0x11000
SETTINGS_FAMILY=0x63000002
MAX_BYTES=1024**2
# (codice, radice) richiesti da camera_control.group_state.
ABILITIES={(9,'CAMERAPARA'):'image',(8,'AudioVideoCompressInfo'):'encoding',(14,'VideoPicAbility'):'osd/motion'}
GROUP_ABILITY={'image':(9,'CAMERAPARA'),'encoding':(8,'AudioVideoCompressInfo'),'osd':(14,'VideoPicAbility'),'motion':(14,'VideoPicAbility')}

def unavailable():return ET.Element('unavailable')

def request(code,root,channel):
    """Coda del comando: codice in network order e la stessa XML dell'SDK."""
    if (code,root) not in ABILITIES or not re.fullmatch(r'[A-Za-z]{1,32}',root):raise ValueError('Richiesta capacità non valida.')
    if type(channel) is not int or not 1<=channel<=64:raise ValueError('Canale non valido.')
    if root=='AudioVideoCompressInfo':content=f'<AudioChannelNumber>{channel}</AudioChannelNumber><VoiceTalkChannelNumber>{channel}</VoiceTalkChannelNumber><VideoChannelNumber>{channel}</VideoChannelNumber>'
    else:
        tag='ChannelNumber' if root=='CAMERAPARA' else 'channelNO';content=f'<{tag}>{channel}</{tag}>'
    return struct.pack('!I',code)+f'<{root} version="2.0">{content}</{root}>'.encode()

def parse(data,root):
    """Albero XML se valido e con la radice attesa, altrimenti 'unavailable'.

    Come l'SDK considera solo il testo fino al primo NUL; in piu' salta un
    eventuale prefisso binario prima del primo '<'.
    """
    if not isinstance(data,(bytes,bytearray)) or len(data)>MAX_BYTES:return unavailable()
    start=data.find(b'<')
    if start<0:return unavailable()
    body=bytes(data[start:]).split(b'\0',1)[0]
    if b'<!' in body:return unavailable()  # DTD, entita', commenti, CDATA
    try:tree=ET.fromstring(body)
    except ET.ParseError:return unavailable()
    return tree if tree.tag==root else unavailable()

def exchange(device,command,tail,context):
    """Un GET impostazioni/capacita' su una connessione nuova; esiti tradotti come l'SDK."""
    try:
        with device.wire() as wire:
            packet=device.command(command,tail);packet=packet[:4]+struct.pack('!I',SETTINGS_FAMILY)+packet[8:]
            wire.send(packet);_,status,returned,data=wire.frame()
    except native.NativeError as error:raise errors.translate(error,context) from None
    outcome=errors.status_outcome(status,returned,context)
    if outcome is None:return data
    result=errors.error(outcome,context)
    # Raw status of a header-only refusal (pyEzvizApi ``capabilities_error``), for display
    # only: it never turns the refusal into "no capabilities". 13 is already "unsupported".
    if status not in (1,13) and not data:result.rejection_code=status
    raise result

def ability(device,code,root,channel,cache=None):
    """Equivalente nativo di camera_control.ability() per una sessione autenticata."""
    if (code,root) not in ABILITIES:raise ValueError('Richiesta capacità non valida.')
    if type(channel) is not int or not 1<=channel<=64:raise errors.error(errors.INVALID_CHANNEL,errors.ABILITY)
    key=(code,root,channel)
    if cache is not None and key in cache:return cache[key]
    try:tree=parse(exchange(device,ABILITY_COMMAND,request(code,root,channel),errors.ABILITY),root)
    except errors.UnsupportedReply:tree=unavailable()
    # Solo le risposte ricevute vanno in cache: un errore di rete si ritenta al gruppo dopo.
    if cache is not None:cache[key]=tree
    return tree
