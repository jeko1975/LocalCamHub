# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Esiti del protocollo nativo tradotti negli stessi messaggi italiani del percorso SDK.

Il percorso SDK (camera_control, sd_recordings.session/sdk_error) mostra all'utente
un messaggio fisso per contesto e sceglie solo la classe: ripetibile per i codici
di rete, definitiva per credenziali, utente bloccato, parametri e non supportato.
Qui la stessa tabella e' costruita sugli esiti nativi: eccezioni di camera_native
riconosciute dal loro testo esatto e stati wire delle risposte.

Modulo puro: nessun socket, nessuna libreria proprietaria, nessun dato del dispositivo
nei messaggi. I codici SDK elencati servono solo a confrontare i due percorsi.
"""
from localcamhub_app.cameras.hikvision import camera_native as native
from localcamhub_app.cameras.sd_recordings import RecordingError,RetryableRecordingError

# Contesti in cui camera_control/sd_recordings producono un messaggio diverso.
CONFIG='config';LOGIN='login';READ='read';ABILITY='ability';SAVE='save'
MESSAGES={
    CONFIG:'Accesso SD non configurato correttamente.',
    LOGIN:'Accesso SD non riuscito: controllare collegamento e credenziali.',
    READ:'Lettura impostazioni non riuscita: riprovare.',
    ABILITY:'Lettura capacità temporaneamente non disponibile: riprovare.',
    SAVE:'La telecamera ha rifiutato il salvataggio. Rileggere i valori prima di riprovare.',
}
CANCELLED_MESSAGE='Scaricamento interrotto.'

AUTH_FAILED='auth_failed';USER_LOCKED='user_locked';NETWORK_TIMEOUT='network_timeout'
CONNECTION_UNAVAILABLE='connection_unavailable';CONNECTION_CLOSED='connection_closed'
NETWORK_READ='network_read';NETWORK_SEND='network_send';INVALID_DATA='invalid_data'
DEVICE_BUSY='device_busy';NOT_CONFIRMED='not_confirmed';UNSUPPORTED='unsupported'
INVALID_CHANNEL='invalid_channel';UNSUPPORTED_LENSES='unsupported_lenses';CANCELLED='cancelled';MISCONFIGURED='misconfigured'
SESSION_INVALID='session_invalid';WRONG_DEVICE='wrong_device';ACK_INVALID='ack_invalid'
UNCLASSIFIED='unclassified'

# sdk: codici NET_DVR_GetLastError che il percorso SDK tratta allo stesso modo.
# native: come il percorso nativo riconosce l'esito. evidence: livello di prova.
OUTCOMES={
    AUTH_FAILED:{'sdk':(1,),'retryable':False,'native':'login senza sessione, sfida non decifrabile o risposta corta','evidence':'sintetica'},
    USER_LOCKED:{'sdk':(153,),'retryable':False,'native':'non distinguibile da auth_failed: stesso messaggio e stessa classe','evidence':'nessuna prova fisica'},
    NETWORK_TIMEOUT:{'sdk':(10,14),'retryable':True,'native':'scadenza di sessione (80 s) o 8 s senza dati','evidence':'sintetica'},
    CONNECTION_UNAVAILABLE:{'sdk':(7,72),'retryable':True,'native':'connessione TCP 8000 non riuscita','evidence':'sintetica'},
    CONNECTION_CLOSED:{'sdk':(9,73),'retryable':True,'native':'la telecamera chiude la connessione','evidence':'sintetica'},
    NETWORK_READ:{'sdk':(9,),'retryable':True,'native':'errore di ricezione del socket','evidence':'sintetica'},
    NETWORK_SEND:{'sdk':(8,),'retryable':True,'native':'errore di invio del socket','evidence':'sintetica'},
    INVALID_DATA:{'sdk':(11,),'retryable':True,'native':'intestazione/blocco fuori formato o oltre 1 MiB','evidence':'sintetica'},
    DEVICE_BUSY:{'sdk':(5,),'retryable':True,'native':'nessun segnale nativo noto','evidence':'nessuna'},
    NOT_CONFIRMED:{'sdk':(),'retryable':False,'native':'stato wire diverso da 1 o parola di risposta non nulla; conferma SET assente','evidence':'sintetica'},
    UNSUPPORTED:{'sdk':(23,17),'retryable':False,'native':'stato wire 13 senza dati (visto con SDK 23 su GET1004 C90 e GET1286)','evidence':'due comandi GET fisici'},
    INVALID_CHANNEL:{'sdk':(4,),'retryable':False,'native':'canale fuori 1..64 rifiutato prima della rete','evidence':'controllo locale'},
    UNSUPPORTED_LENSES:{'sdk':(),'retryable':False,'native':'login con primo canale fuori 1..64 o numero obiettivi fuori 1..4, che l\'SDK accetterebbe','evidence':'sintetica'},
    CANCELLED:{'sdk':(),'retryable':False,'native':'stop impostato','evidence':'sintetica'},
    MISCONFIGURED:{'sdk':(),'retryable':False,'native':'host/utente/password non validi prima della rete','evidence':'sintetica'},
    # Con la parola temporizzata (2026-11-27) il 151 non dovrebbe piu' comparire: se compare e'
    # una sessione invalidata, mai una capacita' non supportata. Ripetibile: basta un nuovo login.
    SESSION_INVALID:{'sdk':(),'retryable':True,'native':'stato wire 151 (NativeSessionInvalid)','evidence':'telecamera C6N con parola fissa; banco SDK'},
    WRONG_DEVICE:{'sdk':(),'retryable':False,'native':'seriale del login diverso da quello registrato per la riga','evidence':'sintetica'},
    ACK_INVALID:{'sdk':(43,),'retryable':False,'native':'ACK con stato 1 ma dimensione diversa da 16 o quarta parola non 0/5 (NativeAckError)','evidence':'banco SDK'},
}
SDK_RETRYABLE=frozenset((5,7,8,9,10,11,14,72,73))  # sd_recordings.sdk_error
SDK_CODES={1:AUTH_FAILED,153:USER_LOCKED,10:NETWORK_TIMEOUT,14:NETWORK_TIMEOUT,7:CONNECTION_UNAVAILABLE,72:CONNECTION_UNAVAILABLE,
           9:CONNECTION_CLOSED,73:CONNECTION_CLOSED,8:NETWORK_SEND,11:INVALID_DATA,5:DEVICE_BUSY,4:INVALID_CHANNEL,23:UNSUPPORTED,
           43:ACK_INVALID}
# SDK 151 resta fuori da SDK_CODES: il percorso SDK lo riceve dopo i suoi tre login e non lo
# ripete (sd_recordings.sdk_error). Lo stato wire 151 nativo e' invece SESSION_INVALID.
# Stato wire -> errore SDK per la stessa risposta (banco 2026-11-27, uguale su PTZ, ability e GET).
SDK_STATUS_ERRORS=native.SDK_STATUS_ERRORS
sdk_status_error=native.sdk_status_error
# Codici che camera_control tratta come "gruppo non disponibile" invece che errore.
SDK_UNAVAILABLE={READ:frozenset((17,23)),ABILITY:frozenset((17,23,1000))}
# Stati wire equivalenti. 13 e' osservato; 17/23/1000 per le capacita' seguono il
# precedente di camera_native_network e non sono stati osservati su una telecamera.
WIRE_UNAVAILABLE={READ:frozenset((13,)),ABILITY:frozenset((13,17,23,1000))}

# Testi esatti delle eccezioni di camera_native (vedi test di copertura).
NATIVE_MESSAGES={
    'Accesso SD non configurato correttamente.':MISCONFIGURED,
    'Collegamento SD non disponibile: riprovare.':CONNECTION_UNAVAILABLE,
    'Scaricamento interrotto.':CANCELLED,
    'Trasferimento SD in attesa della rete: riprovare.':NETWORK_TIMEOUT,
    'Invio del comando SD interrotto: riprovare.':NETWORK_SEND,
    'Lettura SD interrotta: riprovare.':NETWORK_READ,
    'La telecamera ha chiuso il trasferimento SD: riprovare.':CONNECTION_CLOSED,
    'Risposta SD oltre il limite previsto.':INVALID_DATA,
    'Intestazione SD non valida.':INVALID_DATA,
    'Blocco SD non valido.':INVALID_DATA,
    'Autenticazione SD non supportata dalla telecamera.':AUTH_FAILED,
    'Autenticazione SD non valida.':AUTH_FAILED,
    'Accesso SD rifiutato: controllare le credenziali.':AUTH_FAILED,
    'Obiettivi SD non supportati dalla telecamera.':UNSUPPORTED_LENSES,
    'Sessione SD non disponibile.':NOT_CONFIRMED,
    native.SESSION_INVALID_MESSAGE:SESSION_INVALID,
    native.IDENTITY_MESSAGE:WRONG_DEVICE,
    'Conferma della telecamera non valida.':ACK_INVALID,
    # Testi di camera_native_settings (gia' RecordingError).
    'Risposta impostazioni non confermata: rileggere prima di salvare.':NOT_CONFIRMED,
    'Salvataggio inviato: rileggere i valori prima di riprovare.':NOT_CONFIRMED,
}
NATIVE_SAVE_UNCERTAIN=frozenset(('Salvataggio inviato: rileggere i valori prima di riprovare.',))
NETWORK_OUTCOMES=frozenset((NETWORK_TIMEOUT,CONNECTION_UNAVAILABLE,CONNECTION_CLOSED,NETWORK_READ,NETWORK_SEND,INVALID_DATA,DEVICE_BUSY))

class UnsupportedReply(RecordingError):
    """Comando non supportato: camera_control lo mostra come gruppo non disponibile."""

def sdk_outcome(code,context):
    """Esito equivalente a un codice NET_DVR_GetLastError nel contesto indicato."""
    if context in SDK_UNAVAILABLE and code in SDK_UNAVAILABLE[context]:return UNSUPPORTED
    outcome=SDK_CODES.get(code,UNCLASSIFIED)
    return NOT_CONFIRMED if outcome==UNSUPPORTED else outcome

def native_outcome(error):
    """Esito di un'eccezione nativa riconosciuta dal suo testo esatto."""
    known=getattr(error,'native_outcome',None)
    if known in OUTCOMES:return known
    if isinstance(error,native.NativeSessionInvalid):return SESSION_INVALID
    if isinstance(error,native.NativeIdentityError):return WRONG_DEVICE
    if isinstance(error,native.NativeAckError):return ACK_INVALID
    if isinstance(error,native.NativeStatusError):return NOT_CONFIRMED
    return NATIVE_MESSAGES.get(str(error),UNCLASSIFIED)

def status_outcome(status,returned,context):
    """None se la risposta e' confermata; altrimenti l'esito dello stato wire."""
    if status==1 and returned==0:return None
    if status==native.SESSION_INVALID_STATUS:return SESSION_INVALID  # mai "non supportato"
    if returned==0 and status in WIRE_UNAVAILABLE.get(context,()):return UNSUPPORTED
    return NOT_CONFIRMED

def retryable(outcome,error=None):
    if outcome in OUTCOMES:return OUTCOMES[outcome]['retryable']
    return isinstance(error,(native.NativeRetryableError,RetryableRecordingError))

def error(outcome,context,*,retry=None,source=None):
    """RecordingError con il messaggio del percorso SDK per quel contesto."""
    if context not in MESSAGES:raise ValueError('Contesto di errore non valido.')
    if outcome==CANCELLED:message=CANCELLED_MESSAGE
    elif outcome==MISCONFIGURED:message=MESSAGES[CONFIG]
    elif outcome==UNSUPPORTED_LENSES:message='Obiettivi SD non supportati dalla telecamera.'  # nessun equivalente SDK
    elif outcome==WRONG_DEVICE:message=native.IDENTITY_MESSAGE  # nessun equivalente SDK: mai ripetibile
    else:message=MESSAGES[context]
    again=retryable(outcome,source) if retry is None else retry
    if context==SAVE or outcome in (CANCELLED,MISCONFIGURED):again=False  # un SET non si ripete mai
    kind=UnsupportedReply if outcome==UNSUPPORTED else RetryableRecordingError if again else RecordingError
    result=kind(message);result.native_outcome=outcome
    return result

def translate(source,context):
    """Converte un'eccezione nativa (o un RecordingError nativo) nel suo equivalente SDK."""
    return error(native_outcome(source),context,source=source)

def login_error(source,*,credentials_sent):
    """Dopo l'invio delle credenziali un errore di rete non si ripete da solo.

    Il protocollo nativo non distingue una telecamera che chiude o tace dopo una
    password errata da un guasto di rete; ripetere tre volte potrebbe bloccare
    l'utente come farebbe NET_DVR_USER_LOCKED. L'SDK non ripete mai il codice 1.
    """
    outcome=native_outcome(source)
    if credentials_sent and outcome in NETWORK_OUTCOMES:outcome=AUTH_FAILED
    return error(outcome,LOGIN,source=source)

def reason(error_value):
    """Codice breve per i log, senza testo del dispositivo."""
    value=getattr(error_value,'native_outcome',None)
    return value if value in OUTCOMES else native_outcome(error_value)
