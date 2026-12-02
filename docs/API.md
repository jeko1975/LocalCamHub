# API di integrazione v1

LocalCamHub espone sotto `/api/v1/` un'API versionata per collegare altri programmi
(gestionali, domotica, controllo accessi, assistenti AI tramite [server MCP](MCP.md)).
L'API è servita dallo stesso gateway HTTPS della pagina, sulla stessa porta (predefinita 9443),
ed è raggiungibile solo dalla LAN configurata, come il resto del gateway.

La descrizione completa delle rotte è in [`openapi-v1.json`](openapi-v1.json), la stessa
servita dal gateway su `GET /api/v1/openapi.json`. Dopo una modifica delle rotte si rigenera con
`python tools/export_openapi.py` (un test verifica che il file sia allineato).

## Autenticazione

- L'amministratore crea i token in **Funzioni > Integrazioni** (stessa autorizzazione di
  *Utenti e PC*). Ogni token ha un nome, una scadenza (da 1 a 730 giorni, predefinita 90),
  gli **scope** e l'**utente** di cui eredita i permessi per telecamera.
- Il token (`lch_<id>_<segreto>`) viene mostrato **una sola volta**. Sul server, nel file
  protetto `api_integrations.json` della cartella dati, resta solo il suo hash SHA-256.
  Se si perde, si revoca e se ne crea un altro.
- Si invia solo nell'intestazione `Authorization: Bearer <token>`. Un token nell'indirizzo
  (`?token=`) viene rifiutato, per non finire nei log o nella cronologia.
- Revoca, scadenza, disattivazione dell'utente o modifica dei suoi permessi hanno effetto
  dalla richiesta successiva, anche sui flussi di eventi già aperti e sui webhook in coda.
- Le rotte v1 hanno un'autenticazione propria: non accettano i cookie della pagina, e i token
  non valgono sulle rotte della pagina. Controlli di Origin, TLS e file protetti delle rotte
  esistenti restano invariati. Una richiesta v1 con un'intestazione `Origin` di un altro sito
  viene rifiutata.
- Un file `api_integrations.json` illeggibile disattiva l'API: nessun token è accettato finché
  il file non viene ripristinato.

## Scope

| Scope | Cosa consente | Permesso per telecamera richiesto | Predefinito |
|---|---|---|---|
| `cameras:read` | elenco telecamere, stato, `GET /status` | Visualizzazione | sì |
| `snapshot` | immagine JPEG istantanea | Visualizzazione | sì |
| `live:view` | diretta WebRTC (WHEP), solo video | Visualizzazione | no |
| `events:read` | eventi recenti e flusso SSE (movimento) | Visualizzazione | sì |
| `plates:read` | ricerca targhe, eventi e immagini targa | Registrazioni + Targhe abilitate sull'utente | no |
| `recordings:read` | elenco e scarico delle clip archiviate | Registrazioni | no |
| `diagnostics:read` | stato di archivio, registrazione, targhe e API | — | sì |
| `settings:read` | impostazioni interne in sola lettura (Hikvision) | Configurazione | no |
| `ptz` | capacità PTZ e comandi move/stop/preset/home | PTZ | no |

Uno scope non concede mai più dei permessi dell'utente: una telecamera senza permesso di
visualizzazione risponde `404` come se non esistesse. **Nessuna rotta v1 modifica impostazioni
o cancella dati**; una funzione del genere, se aggiunta in futuro, avrà uno scope dedicato
spento di default. Le telecamere esposte sono quelle IP; le webcam dei PC (Meet) non sono
incluse in v1.

## Rotte

| Metodo e percorso | Scope |
|---|---|
| `GET /api/v1/token` — utente, scope, scadenza e `server_id` | qualsiasi |
| `GET /api/v1/status` | `cameras:read` |
| `GET /api/v1/cameras`, `GET /api/v1/cameras/{camera}` | `cameras:read` |
| `GET /api/v1/cameras/{camera}/snapshot?lens=1` → `image/jpeg` | `snapshot` |
| `POST /api/v1/cameras/{camera}/webrtc?lens=1` (offerta `application/sdp`) → 201 + SDP + `Location` | `live:view` |
| `PATCH` / `DELETE /api/v1/webrtc/{session}` — trickle ICE facoltativo, chiusura | `live:view` |
| `GET /api/v1/events?types=motion,plate&camera=&since=&until=&limit=` | `events:read` (+ `plates:read` per le targhe) |
| `GET /api/v1/events/stream?types=&camera=` → `text/event-stream` | `events:read` |
| `POST /api/v1/plates/search` `{"query","start","end","camera","limit"}` | `plates:read` |
| `GET /api/v1/plates/{event}/image` → `image/jpeg` | `plates:read` |
| `GET /api/v1/cameras/{camera}/recordings?start=&end=&limit=` | `recordings:read` |
| `GET /api/v1/recordings/{recording}` → video | `recordings:read` |
| `GET /api/v1/diagnostics` | `diagnostics:read` |
| `GET /api/v1/cameras/{camera}/settings?lens=1` | `settings:read` |
| `GET /api/v1/cameras/{camera}/ptz?lens=1`, `POST /api/v1/cameras/{camera}/ptz` | `ptz` |

`server_id` (in `/token` e `/status`) identifica stabilmente il gateway per le integrazioni:
deriva dal certificato pubblico e cambia solo se il certificato viene rigenerato.

Le date sono ISO 8601 **con fuso orario** (`2026-11-27T08:00:00Z`). Intervalli massimi: eventi e
registrazioni 7 giorni (predefinito ultime 24 ore), ricerca targhe 31 giorni (predefinito ultimi 7).
Le registrazioni elencate sono quelle già archiviate sul server (registrazione diretta e copie
microSD); la ricerca diretta sulla microSD della telecamera resta nella pagina.

Comandi PTZ (`POST`): `{"action":"move","lens":1,"direction":"left","speed":0.3,"duration":0.25}`
(`direction`: up, down, left, right, up_left, up_right, down_left, down_right, zoom_in, zoom_out;
velocità 0.1–1; durata 0.1–0.5 s, poi la telecamera si ferma da sola), `{"action":"stop"}`,
`{"action":"preset","preset":"<token>"}`, `{"action":"home"}`. Creare o eliminare preset non è
consentito da v1.

## Diretta WebRTC (WHEP)

Per client come Home Assistant che mostrano la diretta senza RTSP in LAN:

1. `POST /api/v1/cameras/{camera}/webrtc?lens=1` con l'offerta SDP (`Content-Type: application/sdp`).
   La risposta `201` contiene la SDP completa del motore video, **con i candidati ICE inclusi**
   (nessun trickle obbligatorio: va bene anche per client che non lo supportano), e
   `Location: /api/v1/webrtc/<sessione>`.
2. Facoltativo: `PATCH /api/v1/webrtc/<sessione>` con `application/trickle-ice-sdpfrag`.
3. `DELETE /api/v1/webrtc/<sessione>` a fine visione.

Regole:

- **Solo ricezione, solo video.** Le sezioni video dell'offerta devono essere `recvonly`. Una sezione
  `m=audio` è accettata solo `recvonly` o `inactive` (molti browser e Alexa la mettono sempre e
  toglierla romperebbe BUNDLE); se la risposta del motore proponesse audio in uscita, la sessione
  viene chiusa e la richiesta risponde `502`. Nessun client v1 può pubblicare audio o video.
- Le sessioni appartengono al token che le ha aperte: un altro token non le vede né le chiude.
- **Revoca immediata**: ogni due secondi il gateway ricontrolla token, scope, permesso
  dell'utente e stato della telecamera; se uno viene meno la diretta viene chiusa nel motore.
- Al massimo 8 dirette aperte per token (una nuova chiude la più vecchia) e 64 in totale.
- Il video viaggia direttamente tra client e motore video sulla porta WebRTC UDP della LAN
  (come per la pagina); il gateway inoltra solo la segnalazione.

## Errori

Sempre JSON: `{"error":{"status":403,"code":"insufficient_scope","message":"..."}}`.

| Stato | `code` |
|---|---|
| 400 | `invalid_request` |
| 401 | `unauthorized` (token assente, errato, scaduto o revocato) |
| 403 | `insufficient_scope`, `forbidden` |
| 404 | `not_found` |
| 429 | `rate_limited`, `camera_busy` — rispettare `Retry-After` |
| 501 | `not_supported` |
| 502 / 504 | `camera_error`, `camera_timeout` |
| 503 | `unavailable` |

## Limiti di frequenza

Per token, a secchio di gettoni: 120 richieste/minuto in generale, 20 snapshot, 20 scaricamenti
(al massimo 2 contemporanei), 30 ricerche targhe, 60 comandi PTZ, 6 letture impostazioni,
10 aperture di flusso eventi (al massimo 4 flussi aperti per token, 32 in totale).
Dieci token non validi in cinque minuti dallo stesso indirizzo bloccano quell'indirizzo per
il resto della finestra.

## Eventi in tempo reale (SSE)

`GET /api/v1/events/stream` mantiene aperta la risposta e invia:

```
id: 3f2a91c0-42
event: motion
data: {"id":"3f2a91c0-42","type":"motion","time":"2026-11-27T08:00:00+00:00","camera":"ingresso","lens":"1","label":"Ingresso","start":"...","end":"..."}
```

Un commento `: keepalive` ogni 15 secondi. Dopo una disconnessione il client può riprendere
con l'intestazione `Last-Event-ID` (finché l'evento è tra gli ultimi 1000 dall'avvio del servizio).

- **Movimento**: segmenti della registrazione diretta in cui l'analisi del movimento ha trovato
  movimento, sulle telecamere con analisi del movimento attiva nell'archivio o con la
  post-analisi targhe sul movimento. Senza analisi del movimento non ci sono eventi di movimento.
- **Targa**: ogni nuova lettura salvata dal riconoscimento targhe (`plate`, `confidence`,
  `event_id` utilizzabile con `/plates/{event}/image`).

## Webhook in uscita

Nella scheda *Webhook* del pannello l'amministratore:

1. elenca le **destinazioni consentite** (`https://host[:porta]`; `http://` solo verso un IP
   privato della LAN). Loopback, link-local, multicast e il server stesso sono sempre esclusi,
   anche se un nome DNS vi punta al momento dell'invio. I redirect non vengono seguiti e i
   certificati sono sempre verificati con l'archivio di sistema;
2. crea il webhook scegliendo URL (dentro una destinazione consentita), eventi (`motion`, `plate`)
   e un **token attivo**: il webhook riceve solo gli eventi che quel token potrebbe leggere e si
   ferma se il token viene revocato o scade.

Ogni consegna è un `POST` JSON `{"id","webhook","type","created","event":{...}}` con:

- `X-LocalCamHub-Event`, `X-LocalCamHub-Delivery` (identificativo univoco),
- `X-LocalCamHub-Timestamp` (secondi Unix),
- `X-LocalCamHub-Signature: v1=<hex>` = HMAC-SHA256 con il segreto del webhook (`whsec_...`,
  mostrato una sola volta) sul testo `<timestamp>.<corpo esatto>`.

Verifica lato ricevitore (Python):

```python
import hmac, hashlib, time

def verifica(segreto: str, timestamp: str, corpo: bytes, firma: str) -> bool:
    if abs(time.time() - int(timestamp)) > 300:
        return False  # consegna troppo vecchia: possibile ripetizione
    atteso = 'v1=' + hmac.new(segreto.encode(), timestamp.encode() + b'.' + corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(atteso, firma)
```

Risposte 2xx confermano la consegna; errori di rete, 429 e 5xx vengono ritentati dopo 1, 5 e
25 secondi. La coda per webhook è limitata a 200 eventi: oltre, gli eventi vengono scartati e
contati nella diagnostica.

## Audit

`log/api_audit.log` nella cartella dati (protetto, ruotato a 5 MB, tre copie): una riga JSON per
richiesta con ora, identificativo del token, indirizzo, metodo, **modello** della rotta (es.
`/api/v1/cameras/{camera}/snapshot`), telecamera, esito e durata; più le operazioni del pannello
e le consegne dei webhook. Mai segreti, mai query string, mai testo targa.

## Esempio

```powershell
$h = @{ Authorization = "Bearer $(Get-Content .\localcamhub.token)" }
Invoke-RestMethod -Uri https://192.168.1.10:9443/api/v1/cameras -Headers $h
```

Il certificato del gateway è autofirmato: sul PC client va considerato attendibile `server.crt`
(oppure indicato esplicitamente al programma, come fa il server MCP). Non disattivare mai la
verifica TLS.
