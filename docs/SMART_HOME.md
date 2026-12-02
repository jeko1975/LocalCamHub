# LocalCamHub con Home Assistant, Alexa e Google Home

Stato al 2026-11-27. Le fonti sono in fondo, con la data di consultazione.
LocalCamHub resta **solo LAN e privato**. Niente di quanto descritto qui richiede di
esporre il gateway su internet, e niente di ciò che richiede un account cloud è stato
attivato. Le scelte che spettano al proprietario sono elencate nella sezione
[Decisioni richieste](#decisioni-richieste-al-proprietario).

## In breve

| Via | LocalCamHub esposto? | Cloud o account | Cosa si ottiene | Raccomandazione |
|---|---|---|---|---|
| **A. Home Assistant in LAN** (integrazione `localcamhub`) | no | nessuno | diretta WebRTC, istantanee, movimento, targhe (opzionali), archivio, PTZ, automazioni | **sì, implementata** |
| **B. A + Nabu Casa** (Home Assistant Cloud, a pagamento) | no | abbonamento Nabu Casa, account Amazon/Google | Alexa: diretta su Echo Show (HA ≥ 2026.11, WebRTC), sensori di movimento, annunci. Google: solo comandi/scene, niente video senza RTSP | **no per ora** (decisione del proprietario, 2026-11-27) |
| A + configurazione manuale di HA verso Alexa/Google | no, ma **HA esposto** su internet (HTTPS 443, certificato pubblico) | progetto Google Cloud / skill e Lambda AWS | come B | no |
| Matter 1.5 (LocalCamHub come camera Matter) | no | dipende dal controller | in teoria diretta locale | non ora: i controller non sono pronti e serve molto sviluppo |
| Skill dirette (Alexa Smart Home, Google Cloud-to-cloud) | **sì** (OAuth e fulfillment pubblici) | account sviluppatore, certificazione per l'uso pubblico | tutto, ma da mantenere | no |

> **Decisione del proprietario (2026-11-27): niente Nabu Casa per ora, resta tutto in
> LAN.** Si usa solo la via A. Alexa e Google non vengono collegati. La sezione 3 resta
> come riferimento, nel caso la decisione cambi.
>
> **Altre decisioni dello stesso giorno:** installazione **manuale** (niente HACS né
> repository pubblico), diretta **sì** (`live:view` sul token di HA), targhe **sì** in
> HA. La procedura risultante è in [Installazione decisa](#installazione-decisa-2026-11-27).

La via raccomandata è A, con B come estensione facoltativa. Home Assistant parla con
LocalCamHub solo in LAN, con un token API v1 limitato per scope e per camera. Il
certificato viene fissato e la verifica TLS non si può disattivare. Alexa e Google, se il
proprietario lo decide, arrivano a Home Assistant tramite il tunnel in uscita di Nabu
Casa e non toccano mai LocalCamHub.

## 1. Valutazione delle vie

### a) Home Assistant come ponte

- **Nabu Casa / Home Assistant Cloud.** È l'abbonamento opzionale che aggiunge
  l'integrazione con Alexa e Google Assistant, con 30 giorni di prova. Per la pagina HA
  il servizio sarà rinominato "Home Assistant Link" dal 2026-12-02. La connessione è in
  uscita, dalla casa al cloud: niente porte aperte né sul router né su LocalCamHub.
- **Configurazione manuale.** Per Google Assistant HA dev'essere *externally accessible
  with a hostname and SSL certificate*, con un progetto nella Google Home Developer
  Console e la HomeGraph API. Per Alexa HA dev'essere raggiungibile da internet in HTTPS
  sulla porta 443, con un certificato di una CA approvata da Amazon (*a self-signed
  certificate will not work*), più una skill Smart Home e una funzione AWS Lambda. In
  entrambi i casi **è Home Assistant a essere esposto**, non LocalCamHub. È comunque
  un'esposizione su internet, quindi non è raccomandata.
- **Cosa passa davvero.** Dal codice di HA 2026.10.4 e 2026.11.3:
  - **Google** (`google_assistant/trait.py`): `CameraStream` annuncia solo
    `"cameraStreamSupportedProtocols": ["hls"]`, con un URL pubblico di HA (`get_url`).
    Una camera solo WebRTC non dà quindi video su Nest Hub o Chromecast. Il video serve
    HLS, cioè una sorgente RTSP leggibile da HA, più un URL esterno: con Nabu Casa,
    l'accesso remoto attivo. Inoltre Google accetta i `binary_sensor` solo per alcune
    classi (porta, finestra, fumo, CO e simili, **non motion**) e le entità `event` solo
    di classe `doorbell`.
  - **Alexa** (`alexa/entities.py`, `alexa/handlers.py`): dalla 2026.11 esiste
    `Alexa.RTCSessionController`, la diretta di Echo Show in WebRTC, per ogni camera con
    WebRTC nativo come quelle di questa integrazione. Alexa invia un'offerta SDP e vuole
    una risposta completa con almeno un candidato IPv4, senza trickle ICE. La
    segnalazione va da Alexa a Nabu Casa a HA a LocalCamHub in LAN. Il video va
    direttamente da Echo Show a MediaMTX in LAN, oppure passa dai relay TURN di Nabu Casa
    se l'Echo non raggiunge la LAN. Il vecchio `CameraStreamController` HLS resta, ma
    richiede il componente `stream`, una sorgente RTSP e un URL HTTPS esterno. I sensori
    di movimento arrivano ad Alexa come Motion Sensor, che richiede i Proactive Events,
    automatici con Nabu Casa. Con `display_categories: CAMERA` Alexa annuncia "Person
    detected at …".

### b) Matter, comprese le telecamere della 1.5

- La specifica Matter 1.5 (2025-11-20) introduce i tipi Camera, Snapshot Camera, Video
  Doorbell e Intercom. Prevede streaming WebRTC, PTZ, più flussi e zone, ma niente
  registrazione né analisi video.
- Home Assistant 2026.11 *supporta le telecamere Matter 1.5* **come controller**: HA usa
  camere Matter, non espone le proprie entità come dispositivi Matter, e serve un Matter
  Server abbastanza recente. Il supporto non è quindi un ponte da HA verso Alexa o Google.
- Perché LocalCamHub compaia via Matter in Alexa o Google, LocalCamHub stesso dovrebbe
  diventare un dispositivo, o un bridge, Matter 1.5 Camera. Servirebbero:
  - uno stack Matter (per esempio matter.js, che ha aggiunto le API camera nella 1.5);
  - la gestione del fabric e del commissioning;
  - per i prodotti, la certificazione CSA con un Vendor ID. Per uso privato bastano i
    VID/PID di test, ma Google accetta dispositivi non certificati solo tramite un
    progetto sviluppatore.
- A novembre 2026 le fonti non concordano sul supporto telecamere Matter nei controller
  Google Home e Alexa. Solo SmartThings risulta certo, e non ho trovato annunci ufficiali
  Google o Amazon che confermino il rilascio.
- **Conclusione.** Matter è promettente sul lungo periodo: è locale e non richiede porte
  in ingresso. Oggi però non è usabile per questo scopo e costerebbe molto sviluppo. Da
  rivalutare quando Google e Amazon pubblicheranno il supporto ufficiale.

### c) Skill dirette

- **Alexa Smart Home skill** (CameraStreamController o RTCSessionController). Richiede:
  - un endpoint AWS Lambda;
  - l'account linking OAuth, con un server di autorizzazione **raggiungibile da Amazon**;
  - per HLS o RTSP, flussi su TLS 443 pubblici;
  - per WebRTC, una segnalazione verso un servizio nostro.
- **Google Cloud-to-cloud.** Richiede un fulfillment HTTPS pubblico, l'account linking
  OAuth, la Home Graph API e, per pubblicare, la certificazione Google. In modalità test
  funziona solo per gli account sviluppatore.
- Entrambe vogliono un servizio nostro esposto su internet, da mantenere e mettere in
  sicurezza (OAuth, token, revoca). **Escluse** senza una decisione esplicita del
  proprietario. Comunque farebbero lo stesso lavoro che Nabu Casa fa già per HA.

### MQTT con discovery di Home Assistant (valutato, non implementato)

- **A favore.** È uno standard diffuso e permette il push senza tenere connessioni HTTP
  aperte. La discovery crea entità `binary_sensor`, `sensor`, `event` e `image`.
- **Contro.**
  - Serve un broker, un servizio in più con credenziali e ACL proprie.
  - MQTT non trasporta il video: per la diretta servono comunque WebRTC o RTSP.
  - I permessi per camera diventerebbero ACL del broker, fuori dal registro accessi di
    LocalCamHub.
  - La discovery non dà config flow, reauth né il TLS fissato del gateway.
- **Decisione.** Push tramite l'API v1: flusso SSE, con webhook firmati HMAC come
  alternativa. MQTT ha senso solo se il proprietario ha già un broker e vuole usare gli
  eventi anche fuori da HA: sarebbe un pubblicatore lato server, da chiedere alla sessione
  api-mcp.

## 2. Integrazione Home Assistant

Codice: [`integrations/homeassistant/custom_components/localcamhub/`](../integrations/homeassistant/custom_components/localcamhub/).
Richiede Home Assistant **2026.10 o successivo**, che usa `via_device_id` e l'API WebRTC
asincrona. Il WebRTC per Echo Show richiede la **2026.11**.

### Installazione

- **Manuale**, scelta dal proprietario il 2026-11-27: copiare la cartella
  `custom_components/localcamhub` dentro la cartella `config/custom_components/` di Home
  Assistant e riavviare.
- **HACS / Marketplace** (non adottato, solo riferimento). Da HA 2026.11, HACS è integrato come "Marketplace" e i
  repository custom si aggiungono con *Add from link*. Il Marketplace e HACS vogliono un
  **repository GitHub pubblico** con `custom_components/<nome>/` e `hacs.json` alla
  radice. Il repository LocalCamHub è privato e l'integrazione sta in una sottocartella.
  La cartella `integrations/homeassistant/` è già strutturata come la radice di un
  repository HACS (`hacs.json`, `custom_components/`, `brand/` nell'integrazione). Per
  renderla installabile va copiata in un repository pubblico dedicato. È una
  [decisione del proprietario](#decisioni-richieste-al-proprietario).

### Installazione decisa (2026-11-27)

1. **Token** in LocalCamHub (*Funzioni → Integrazioni*), dedicato a Home Assistant, con
   un utente che vede solo le camere da portare in HA e ha le **targhe abilitate**.
   Scope: `cameras:read`, `snapshot`, `live:view`, `events:read`, `diagnostics:read`,
   `plates:read`, `ptz` (deciso il 2026-11-27). Con `ptz`, l'utente del token deve avere
   anche il permesso PTZ sulle camere da muovere. I servizi `localcamhub.ptz_*`
   funzionano solo su quelle camere e con al massimo 60 comandi al minuto.
   Scadenza a scelta, al massimo 730 giorni: alla scadenza HA chiede un nuovo token.
2. **Impronta** del certificato letta sul server con il comando PowerShell più sotto.
3. **Copia manuale** di `integrations/homeassistant/custom_components/localcamhub` in
   `config/custom_components/localcamhub` di Home Assistant (versione 2026.10 o
   successiva), poi riavvio di HA.
4. In HA: *Impostazioni → Dispositivi e servizi → Aggiungi integrazione → LocalCamHub*.
   Inserire l'URL `https://<IP del server>:9443`, il token e l'impronta.
5. *Configura* sull'integrazione: lasciare "Flusso eventi (SSE)" e attivare **Eventi
   targhe**.
6. **Targhe: conservazione per 10 giorni** (decisione del 2026-11-27). Il recorder di
   HA registra gli eventi `localcamhub_plate`, con il testo della targa, per i giorni
   di `purge_keep_days`: 10 è il valore predefinito, quindi **non serve configurare
   nulla**. Non aggiungere l'esclusione `recorder: exclude`. Se in HA `purge_keep_days`
   è già stato alzato per altri motivi, la conservazione delle targhe si allunga di
   conseguenza: tenerlo a 10, o escludere l'evento. Le entità `event` non salvano
   comunque il testo nello storico degli stati. **L'informativa privacy va aggiornata**
   per citare la conservazione delle targhe in Home Assistant per 10 giorni.

Aggiornamenti: si ricopia la cartella e si riavvia HA. La diretta richiede che sul
gateway ci sia l'API v1 con la WebRTC (ramo api-mcp o api-flaky integrato su main).

### Token API v1

Il token si crea in LocalCamHub da **Funzioni → Integrazioni** (vedi `docs/API.md` del
ramo api-mcp). Eredita i permessi per camera dell'utente scelto, scade (da 1 a 730
giorni) e viene mostrato una sola volta. Dagli solo ciò che serve:

| Scope | Serve per | Predefinito sul gateway |
|---|---|---|
| `cameras:read` | obbligatorio: elenco e stato delle camere | sì |
| `snapshot` | istantanee (anteprime, `camera.snapshot`) | sì |
| `live:view` | diretta WebRTC nella scheda della camera e su Echo Show | **no** |
| `events:read` | movimento in push (SSE o webhook) | sì |
| `diagnostics:read` | motore video e sensori dell'archivio | sì |
| `plates:read` | eventi targa: servono anche le targhe abilitate sull'utente del token | no |
| `ptz` | servizi `localcamhub.ptz_*` e preset: senza questo scope i servizi non vengono neanche registrati | no |

I permessi per camera valgono comunque:
- una camera che l'utente non può vedere non esiste per il token (`404`) e non diventa
  entità;
- `permissions.live`, `.snapshot`, `.events`, `.plates` e `.ptz` di ogni camera
  decidono quali funzioni offre la sua entità.

La revoca, la scadenza o la modifica dei permessi valgono dalla richiesta successiva. Il
gateway chiude il flusso eventi e le dirette aperte, e HA chiede un nuovo token (reauth).

### Verifica TLS: impronta o certificato

Il certificato di LocalCamHub è una foglia autofirmata con l'IP in SAN, valida 365
giorni (`video_server.init_config`). Ci sono due modi, e nessuno disattiva la verifica.

1. **Impronta SHA-256 (pinning).** Sul server, in PowerShell, leggi l'impronta del
   certificato. `server.crt` si trova nella cartella dati di LocalCamHub
   (`LOCALCAMHUB_DATA_DIR`). Il comando legge un file e non modifica nulla:
   ```powershell
   $c = New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 '<cartella dati>\server.crt'; [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($c.RawData)).Replace('-',':')
   ```
   Il config flow mostra l'impronta che il gateway presenta in rete e chiede di scrivere
   quella letta sul server. Se sono diverse si ferma. Il token parte solo dopo, e solo
   su una connessione che corrisponde all'impronta.
2. **Certificato PEM.** Incolla `server.crt`, solo la parte pubblica: il flow rifiuta
   qualunque cosa contenga `PRIVATE KEY`. Diventa l'unica radice fidata e viene
   verificato anche l'indirizzo.

Se il certificato viene rigenerato, cambiano sia l'impronta sia il `server_id` del
gateway, che ne deriva. HA mostra un avviso ("Certificato LocalCamHub cambiato" o
"Identità LocalCamHub cambiata") e non si collega. Si usa *Riconfigura* dalla scheda
dell'integrazione, verificando di nuovo l'impronta sul server. Entità e dispositivi
restano gli stessi, perché la loro chiave è il `server_id` della prima configurazione.

### Entità

Per ogni camera si crea un dispositivo con il nome (`label`) della camera in
LocalCamHub, collegato al dispositivo del gateway.

| Entità | Tipo | Condizione | Note |
|---|---|---|---|
| `camera.<nome>` (una per obiettivo) | camera | sempre | istantanee con `snapshot`; diretta WebRTC nativa via WHEP del gateway con `live:view`; `unavailable` se il canale non è pronto |
| Movimento | binary_sensor `motion` | `events:read` + `permissions.events` | acceso a ogni evento; spento dopo N secondi (opzione, 30 predefinito); `unavailable` se il flusso eventi cade; attributi `start`, `end`, `lens` |
| Collegata | binary_sensor `connectivity` (diagnostica) | sempre | almeno un canale pronto nel motore video |
| Registrazione | binary_sensor `running` (diagnostica) | `diagnostics:read` | registrazione continua attiva per la camera; attributo `motion_analysis` |
| Targa | event `plate_recognized` | `plates:read` + targhe sull'utente + `permissions.plates` + opzione "Eventi targhe" | testo, affidabilità e id **non** nello storico degli stati |
| Spazio libero, uso disco %, quota registrazione continua, errori copie | sensor | `diagnostics:read` | sul dispositivo del gateway, solo con l'archivio configurato |
| Flusso eventi, motore video | binary_sensor (diagnostica) | `events:read` / `diagnostics:read` | |

**Movimento.** Il gateway pubblica un evento per ogni segmento di registrazione in cui
l'analisi ha trovato movimento. Lo fa solo sulle camere con analisi del movimento
attiva nell'archivio o con la post-analisi targhe, e l'evento arriva a segmento
analizzato, quindi con qualche decina di secondi di ritardo. Non esiste un evento di
"fine movimento": il sensore si spegne dopo il ritardo scelto. Va bene per automazioni
e storico, non per un allarme istantaneo.

Eventi sul bus:
- `localcamhub_motion`: `camera`, `active`, `start`, `end`, `lens`;
- `localcamhub_plate`: `camera`, `camera_name`, `lens`, `time`, `plate`, `confidence`,
  `event_id`.

Servizi, solo con lo scope `ptz` e `permissions.ptz`:
- `localcamhub.ptz_move`: `direction` (up, down, left, right, diagonali, zoom_in,
  zoom_out), `speed` da 0.1 a 1, `duration` da 0.1 a 0.5 s; poi la camera si ferma da
  sola;
- `localcamhub.ptz_stop`;
- `localcamhub.ptz_home`;
- `localcamhub.ptz_preset`: `preset`, l'identificativo del preset. I preset si leggono
  una volta all'avvio (`GET /cameras/{id}/ptz`) e compaiono nell'attributo `presets`
  della camera. Creare o cancellare preset non è possibile.

Diagnostica scaricabile: token, segreti, certificato, dati dell'utente del token e
statistiche dei webhook sono oscurati.

**Limiti di frequenza del gateway**, per token:
- 120 richieste al minuto;
- 20 istantanee al minuto: l'integrazione riusa un'istantanea per 10 s e, se riceve
  `429`, mostra l'ultima;
- 60 comandi PTZ al minuto;
- 4 flussi di eventi aperti.

Con molte camere visibili insieme in una dashboard, conviene un token dedicato a HA.

### Aggiornamenti push

- **Flusso eventi (SSE)**, predefinito: connessione in uscita da HA verso
  `GET /api/v1/events/stream?types=motion[,plate]`. Si riconnette con attese crescenti
  fino a 120 s, oppure dopo `Retry-After` in caso di `429`, e riprende da
  `Last-Event-ID`. Gli eventi con un id già visto vengono scartati.
- **Webhook firmato.** Nelle opzioni si sceglie "Webhook firmato". HA genera un webhook
  `local_only`, che rifiuta le richieste da internet e da Nabu Casa, e ne mostra l'URL.
  In LocalCamHub (*Funzioni → Integrazioni → Webhook*) si consente quella destinazione
  e si crea il webhook con quell'URL, gli eventi `motion` (più `plate`) e lo stesso
  token. Il segreto `whsec_…`, che LocalCamHub mostra una sola volta, si incolla in HA.
  - Firma verificata: `X-LocalCamHub-Signature: v1=<HMAC-SHA256(segreto, timestamp +
    "." + corpo)>`, con un timestamp di non più di 5 minuti.
  - Il gateway non consegna mai verso loopback né verso sé stesso: un HA installato
    sullo stesso server di LocalCamHub deve usare l'SSE.
- **Solo polling** ogni 60 s: senza movimento né targhe.

### Targhe: dato personale

La targa di un veicolo è un **dato personale** (GDPR). Per questo:
- gli eventi targa sono **spenti in partenza**. Servono lo scope `plates:read`, le
  targhe abilitate sull'utente del token, il permesso targhe sulla camera e l'opzione
  esplicita in HA;
- le entità `event` non salvano testo e affidabilità nello storico degli stati;
- l'evento `localcamhub_plate` sul bus contiene invece il testo, e il recorder di HA
  registra gli eventi.

Per non conservarli in HA:

```yaml
recorder:
  exclude:
    event_types:
      - localcamhub_plate
```

Chi usa le targhe in automazioni o notifiche ne diventa responsabile: base giuridica,
informativa, tempi di conservazione. Non inoltrare le targhe ad Alexa o Google: le
integrazioni HA non le espongono comunque, perché le entità `event` non sono supportate.

## 3. Alexa e Google tramite Home Assistant (parte locale)

L'integrazione è già pronta per essere esposta. Le camere sono entità `camera` con
WebRTC nativo, il movimento è `binary_sensor` di classe `motion` e i nomi sono quelli
delle camere. Conviene dare in LocalCamHub nomi facili da pronunciare ("Cancello",
"Ingresso", "Cortile"), perché sono quelli che userà l'assistente.

### Con Nabu Casa (non adottata: decisione del 2026-11-27, solo riferimento)

1. In HA: *Impostazioni → Home Assistant Cloud*, accedere e attivare **Alexa** e/o
   **Google Assistant**. Secondo il codice di HA 2026.11.3, l'*accesso remoto* non serve
   né per Alexa WebRTC né per i sensori: lasciarlo spento. Va però provato sul campo.
2. *Impostazioni → Assistenti vocali → Esponi*: esporre solo le entità volute:
   - `camera.*`: Echo Show (HA ≥ 2026.11, token con `live:view`), con il video in LAN;
   - i `binary_sensor` di movimento: routine Alexa;
   - script e scene, per esempio "porta il cancello sul preset Ingresso" con
     `localcamhub.ptz_preset`: Alexa e Google.

   Non esporre le entità di diagnostica né quelle delle targhe.
3. Alexa: *"Alexa, mostra Cancello"* su Echo Show; routine "quando Cancello rileva
   movimento", con il ritardo descritto sopra. Per l'annuncio "Person detected" su tutti
   gli Echo, in YAML (il nome dell'entità è un esempio e dipende dalla lingua di HA):
   ```yaml
   cloud:
     alexa:
       entity_config:
         binary_sensor.cancello_movimento:
           display_categories: CAMERA
   ```
4. Google: comandi e scene funzionano; il **video su Nest Hub no**, perché HA offre a
   Google solo HLS, che richiede una sorgente RTSP. L'API v1 non pubblica RTSP, e
   MediaMTX ascolta RTSP solo su 127.0.0.1. Vedi le decisioni.

Limiti noti:
- Echo Show richiede IPv4. La risposta WHEP del gateway contiene il candidato IPv4 LAN
  di MediaMTX;
- il gateway accetta l'offerta di Alexa: video in sola ricezione, audio `recvonly`;
- al massimo 8 dirette aperte per token, e una nuova chiude la più vecchia;
- se l'Echo è in un'altra rete, il video passa dai relay TURN di Nabu Casa.

### Configurazione manuale (sconsigliata)

Le procedure ufficiali sono nelle pagine `google_assistant` e `alexa.smart_home` di HA.
Entrambe richiedono **Home Assistant esposto su internet** in HTTPS con un certificato
pubblico, più un progetto Google Home Developer Console o una skill e una Lambda AWS. È
un'esposizione su internet: serve una decisione del proprietario, e Nabu Casa ottiene lo
stesso risultato senza porte aperte.

## 4. API v1 usata (ramo api-mcp)

Il client segue `docs/API.md` e `docs/openapi-v1.json` del ramo `api-mcp`, confrontati
con `api_v1.py` (commit `388776a` del ramo api-mcp, che include la diretta WHEP voluta dal
proprietario; la stessa API è in `c2d00a6` sul ramo api-flaky, da integrare su main). I test usano un finto server che ne replica forme, errori JSON e
regole SDP (`integrations/homeassistant/tests/fake_server.py`).

Tutte le chiamate sono server-to-server, con `Authorization: Bearer <token>` e senza
`Origin`.

| Metodo e percorso | Uso in HA |
|---|---|
| `GET /api/v1/token` | verifica del token, scope, `plates_enabled`, `server_id` (id della voce) |
| `GET /api/v1/cameras` | entità: `id`, `label`, `channels[].ready`, `permissions` |
| `GET /api/v1/cameras/{id}/snapshot?lens=` | istantanee |
| `POST /api/v1/cameras/{id}/webrtc?lens=` → `Location: /api/v1/webrtc/<sessione>`; `PATCH` / `DELETE` | diretta nativa; il client accetta solo `Location` sullo stesso host sotto `/api/v1/webrtc/` |
| `GET /api/v1/cameras/{id}/ptz?lens=`, `POST /api/v1/cameras/{id}/ptz` | preset e comandi |
| `GET /api/v1/events/stream?types=` | movimento e targhe in push |
| `GET /api/v1/diagnostics` | motore, archivio |
| Webhook `{id, webhook, type, created, event}` firmati `v1=` | push alternativo |

Differenze rispetto alla proposta iniziale, ora risolte nel client:
- `/me` + `/server` → `/token`;
- `name` → `label`, `online` → `channels[].ready`, un'entità per obiettivo;
- niente `active` nel movimento;
- PTZ a direzioni, con preset a token stringa e `home`;
- firma `v1=` invece di `sha256=`, segreto generato dal gateway;
- nessun `rtsp_url`.

La WHEP v1 segue queste regole:
- `live:view` è spento in partenza e richiede il permesso di visualizzazione;
- audio solo `recvonly` o `inactive`;
- sessioni legate al token, revocate entro 2 s;
- al massimo 8 dirette per token;
- `503 unavailable` se la camera non è collegata al motore.

**Attenzione all'unione:** finché api-flaky non è integrato, `origin/main` ha l'API v1
senza la WebRTC. Con quella versione le camere in HA hanno solo istantanee: l'offerta
riceve `404` e la scheda mostra un errore di diretta.

## 5. Test

- Integrazione HA: 37 test, di cui uno saltato su HA 2026.10. Girano con
  `pytest-homeassistant-custom-component` in un venv separato (HA 2026.10.4) e un finto
  server API v1 in **TLS vero** su 127.0.0.1, con un certificato autofirmato generato al
  volo come quello del gateway. Coprono:
  - pinning dell'impronta e del certificato, impronta sbagliata senza che il token parta,
    host diverso dal certificato;
  - errori JSON tipizzati, `429` con `Retry-After`;
  - config flow, reauth, riconfigura dopo la rigenerazione del certificato, opzioni
    webhook, rifiuto di `http://` e della chiave privata;
  - entità, obiettivi multipli, camere spente, cache delle istantanee sotto il limite;
  - push SSE con ripresa da `Last-Event-ID`, eventi duplicati, spegnimento del
    movimento;
  - targhe solo con scope, utente e opzione;
  - WebRTC con audio `recvonly`, trickle e chiusura;
  - servizi PTZ con scope, permessi e preset;
  - webhook con firma `v1=` buona e sbagliata;
  - avvisi di certificato e identità cambiati;
  - diagnostica oscurata.
- Il test della negoziazione Alexa/Echo Show (`test_alexa_echo_show_negotiation`) usa il
  codice di HA 2026.11, che il pacchetto di test non supporta ancora: oggi viene
  saltato, ed è verificato leggendo il codice di HA 2026.11.3.
- Su Windows `run_tests.py` fornisce moduli finti per `fcntl` e `resource` e disattiva
  il blocco dei socket di pytest, solo per i test: HA non gira su Windows, e i test
  parlano solo con 127.0.0.1.

```powershell
cd integrations\homeassistant; python run_tests.py -q
```

Nessuna telecamera reale e nessuna istanza HA reale sono state usate.

## Decisioni richieste al proprietario

1. ~~Nabu Casa (Home Assistant Cloud / Link), sì o no.~~ **Deciso il 2026-11-27: no per
   ora, tutto resta in LAN.** Alexa e Google non sono collegati. Di conseguenza anche il
   punto 3 (RTSP per Google) decade, finché questa decisione non cambia.
2. ~~Token per HA con `live:view`.~~ **Deciso il 2026-11-27: sì**, il token di HA ha
   `live:view`.
3. **RTSP in LAN per token.** Serve solo per l'HLS: video su Google Nest Hub. Oggi
   MediaMTX ascolta RTSP solo su 127.0.0.1. Aprirlo vuol dire autenticazione per
   percorso legata al token (per esempio `authHTTPAddress` di MediaMTX verso il gateway)
   e un `rtsp_url` nell'API v1. Per Google servirebbe anche l'accesso remoto di Nabu
   Casa. Non consigliato, salvo che Google sia indispensabile.
4. ~~Repository pubblico o installazione manuale.~~ **Deciso il 2026-11-27:
   installazione manuale.** Il repository resta privato; `hacs.json` e `brand/` restano
   solo per un eventuale uso futuro.
5. ~~Targhe in HA, sì o no.~~ **Deciso il 2026-11-27: sì.** L'opzione resta spenta
   in partenza e si attiva nella configurazione dell'integrazione. Conservazione
   nel recorder: **10 giorni** (`purge_keep_days` predefinito, nessuna esclusione),
   da citare nell'informativa. Il token ha anche
   `ptz` (deciso il 2026-11-27): tutte le decisioni sono prese.
6. Facoltativo: mostrare l'**impronta SHA-256 del certificato** nella pagina di
   amministrazione del gateway, così da non dover usare PowerShell. È una modifica al
   server, fuori dal perimetro di questa sessione.
7. Matter: nessuna azione ora. Da rivalutare quando Google e Amazon ufficializzano le
   camere Matter 1.5.
8. Coordinamento con la sessione notifiche-push: ha un adattatore "Home Assistant"
   spento in partenza, un webhook verso `notify.mobile_app_*`. Le notifiche in HA si
   possono fare anche con un'automazione sugli eventi di questa integrazione: decidere
   in fase di unione se tenere entrambe le vie.

## Fonti (consultate il 2026-11-27)

- Home Assistant, Google Assistant: <https://www.home-assistant.io/integrations/google_assistant/>
- Home Assistant, Amazon Alexa Smart Home: <https://www.home-assistant.io/integrations/alexa.smart_home/>
- Home Assistant Cloud: <https://www.home-assistant.io/cloud/>
- Home Assistant 2026.11 (camere Matter, Marketplace): <https://www.home-assistant.io/blog/2026/11/04/release-202611/>
- Home Assistant, Marketplace: <https://www.home-assistant.io/integrations/marketplace/>
- Home Assistant, entità camera (WebRTC nativo): <https://contributors.home-assistant.io/core/entities/camera/>
- HACS, requisiti delle integrazioni: <https://hacs.xyz/docs/publish/integration/>
- Codice di Home Assistant 2026.10.4 e 2026.11.3 (PyPI `homeassistant`): `components/google_assistant/trait.py`, `components/alexa/{entities,handlers,capabilities}.py`, `components/camera/`
- Matter 1.5 (CSA, 2025-11-20), riportato da: <https://www.matteralpha.com/industry-news/matter-1-5-introduces-camera-support-finally>, <https://www.macrumors.com/2025/11/20/matter-1-5-camera-support/>
- Stato dei controller Matter per le camere (fonti secondarie, in disaccordo tra loro): <https://the-gadgeteer.com/2026/06/03/matter-1-5-cameras-doorbells-home-security-2026/>, <https://www.matteralpha.com/industry-news/matter-cameras-and-two-way-talk-officially-arrive-in-home-assistant-2026-11>
- Google Cloud-to-cloud CameraStream: <https://developers.home.google.com/cloud-to-cloud/traits/camerastream>
- Le pagine di supporto Nabu Casa (support.nabucasa.com) hanno risposto 403 e non sono state lette.
