# Notifiche push sul telefono

Stato: implementato sul ramo `notifiche-push`. Fonti verificate il 2026-11-27, elencate in fondo.

LocalCamHub invia notifiche sul telefono (Android e iPhone) quando si verificano questi eventi:

- movimento;
- targa riconosciuta;
- telecamera non raggiungibile o di nuovo raggiungibile;
- errori dell'archivio o delle microSD;
- disco dell'archivio quasi pieno.

Il canale principale è **Web Push standard** e non richiede account o app da store:

- RFC 8030: protocollo verso il servizio push del browser;
- RFC 8291: cifratura del messaggio;
- RFC 8292: identificazione VAPID del server;
- RFC 8188: codifica `aes128gcm`.

L'interfaccia web diventa una **PWA installabile** (manifest e service worker).

## 1. Perché Web Push

| Canale | Account o servizio esterno | Android | iPhone | Nota |
|---|---|---|---|---|
| **Web Push (scelto)** | nessun account. Il server parla con il servizio push del browser (Google, Apple, Mozilla) | Chrome, Edge, Firefox, anche senza installare | iOS/iPadOS ≥ 16.4, solo da icona sulla schermata Home | Contenuto cifrato da capo a capo: il servizio push non legge titolo né testo |
| ntfy self-hosted | un server ntfy proprio. Su iOS le notifiche istantanee passano comunque da ntfy.sh | app ntfy | app ntfy, con upstream ntfy.sh | Adattatore pronto, spento |
| ntfy.sh | servizio pubblico; chi conosce l'argomento legge i messaggi | app ntfy | app ntfy | Adattatore pronto, spento |
| Bot Telegram | account Telegram e bot di @BotFather | app Telegram | app Telegram | Adattatore pronto, spento |
| Pushover | account e licenza Pushover | app Pushover | app Pushover | Adattatore pronto, spento |
| App companion di Home Assistant | un'istanza Home Assistant e l'app companion | sì | sì | Webhook LAN pronto, spento. Da coordinare con il ramo `smart-home` |

Web Push è l'unico canale che rispetta i permessi **per utente e per camera** già presenti in LocalCamHub:

- ogni telefono si iscrive con la propria sessione;
- i permessi si ricontrollano a ogni invio.

Gli altri canali hanno un solo destinatario configurato sul server. Per questo sono canali "del proprietario" e restano spenti.

## 2. Vincoli verificati

### 2.1 HTTPS attendibile per il telefono

Oggi il gateway usa un certificato proprio della LAN, generato da `video_server.init_config` e registrato sui PC Windows da `video_certificate.py`:

- autofirmato;
- `CA:FALSE`;
- SAN uguale all'IP del server;
- RSA 3072, SHA-256;
- `serverAuth`;
- validità di 365 giorni.

Il service worker e Web Push funzionano solo in un contesto sicuro *senza errori di certificato*: Chrome rifiuta di scaricare lo script del service worker se il certificato non è attendibile. Sul telefono quindi non basta "continuare comunque" nell'avviso del browser: il certificato va reso attendibile, altrimenti il pannello lo segnala ("Service worker non registrato…").

Sono possibili quattro strade. La scelta spetta al proprietario.

1. **Installare l'attuale certificato sul telefono.** È la soluzione più rapida, ma è fragile.
   - **iPhone.** Si scarica il certificato come profilo e lo si installa. Poi bisogna attivare *Impostazioni › Generali › Info › Impostazioni certificati › Abilita attendibilità totale per i certificati radice*: un profilo installato a mano non è attendibile per TLS finché non lo si abilita lì.
     - Quell'interruttore riguarda i *certificati radice*. Con un foglia `CA:FALSE` può non comparire: va provato su un iPhone reale.
     - Su iOS 18 sono stati segnalati casi in cui l'interruttore mancava, corretti in iOS 18.2.
   - **Android.** Il certificato si installa da *Impostazioni › Sicurezza › Crittografia e credenziali › Installa un certificato › Certificato CA*. Chrome considera anche i certificati aggiunti localmente per le connessioni TLS su TCP.
   - **In entrambi i casi** il certificato scade dopo un anno e la rotazione non è automatica (`init_config` rifiuta di cambiarlo). A ogni rinnovo va reinstallato su tutti i telefoni.
2. **CA locale di LocalCamHub (preparata in questo ramo, §2.5).**
   - Una radice privata, protetta come `server.key` e valida 10 anni, firma un certificato del gateway dedicato ai telefoni, servito su una seconda porta HTTPS.
   - Sui telefoni si installa una volta sola la radice. I rinnovi del certificato del gateway sono automatici e non richiedono interventi.
   - `server.crt` e i PC Windows restano come sono.
3. **Nome di dominio reale con certificato pubblico** (per esempio Let's Encrypt con verifica DNS-01, il nome che punta all'IP LAN in un DNS interno).
   - Nessuna installazione sui telefoni.
   - Servono un dominio e un account presso il DNS o la CA: servizio esterno nuovo.
4. **VPN con HTTPS gestito** (per esempio una rete privata che rilascia certificati per i propri nomi).
   - Risolve anche l'accesso da fuori casa.
   - È un servizio esterno con account.

### 2.2 Uscita verso i servizi push

Il server deve poter aprire connessioni HTTPS (443) in uscita verso:

| Browser | Servizio |
|---|---|
| Chrome / Android | `fcm.googleapis.com` |
| Safari / iOS | `*.push.apple.com`, indicato da Apple e WebKit per chi filtra le uscite |
| Firefox | `updates.push.services.mozilla.com` |
| Edge su Windows | `*.notify.windows.com` |

Il codice accetta **solo** questi servizi (`push_store.PUSH_HOSTS`):

- solo HTTPS, porta standard, senza credenziali nell'URL;
- un client della LAN non può far fare al server richieste verso indirizzi arbitrari.

Non serve un account Apple Developer per Web Push standard.

### 2.3 Fuori casa

- **La notifica arriva comunque.** Il server la consegna al servizio push, che la recapita al telefono ovunque si trovi.
- **Aprire il video richiede di raggiungere il gateway.** Oggi il middleware `policy` accetta solo client della `lan_network`, quindi da fuori casa serve una VPN verso la LAN. Il tocco sulla notifica apre la pagina dell'evento solo se il gateway è raggiungibile; la pagina lo dice.
- **L'anteprima facoltativa non viaggia nel messaggio** (limite di 4 KB). È un link a scadenza che il telefono scarica dal gateway, quindi fuori casa senza VPN la notifica arriva senza immagine.

### 2.4 Requisiti iOS

- iOS/iPadOS ≥ 16.4.
- La pagina va aggiunta alla schermata Home: il manifest ha `display: standalone`.
- Il permesso si chiede solo in risposta a un tocco: nel pannello, `Notification.requestPermission()` è la prima azione del pulsante.
- Ogni push deve mostrare una notifica: il service worker mostra un avviso generico anche per un messaggio illeggibile.
- iOS non mostra l'immagine `image` delle notifiche: l'anteprima vale per Android e desktop.

### 2.5 CA locale per i telefoni (`phone_ca.py`)

**Perché una seconda porta.** I PC Windows riconoscono il gateway dall'impronta esatta di `server.crt` (`avvia_vid.py`, `client_updates.py`, `video_certificate.py`). Se la porta principale servisse un certificato firmato dalla CA, ogni PC andrebbe ridistribuito a mano, perché l'aggiornamento automatico verifica proprio quel certificato. Per questo:

- la porta principale (9443) continua a usare `server.crt`;
- i telefoni usano `phone_port` (predefinita 9444), con lo stesso programma, le stesse sessioni e gli stessi controlli. Origin si confronta con l'host della richiesta, porta compresa.

**La CA.**

- Radice ECDSA P-256, SHA-256, `CA:TRUE` con `pathlen:0`, `keyCertSign` e `cRLSign`, valida 10 anni.
- **Vincoli di nome critici** (RFC 5280 §4.2.1.10): può firmare solo indirizzi IP della `lan_network` e nomi sotto `.invalid`, dominio riservato che non risolve mai. Quindi nessun nome DNS reale.
  - Se la chiave uscisse dal server, non servirebbe a impersonare siti Internet sui telefoni.
  - I test lo verificano con il validatore di `cryptography`.
  - Il rispetto dei vincoli dipende dal sistema del telefono: va provato su un Android e su un iPhone reali.
- La chiave privata sta in `phone-ca.key`, protetta con la stessa DACL di `server.key` prima di scriverci. Il comando non sovrascrive mai una CA esistente, nemmeno incompleta.

**Il certificato del gateway per i telefoni** (`phone.crt`, `phone.key`).

- ECDSA P-256, SAN = IP del server, `serverAuth`, `CA:FALSE`.
- Validità di 397 giorni, mai oltre la scadenza della CA. Apple chiede al massimo 825 giorni; il limite di 398 giorni vale solo per le radici preinstallate, non per quelle aggiunte dall'utente.
- La pagina Apple parla di nome DNS nel SAN: l'IP nel SAN è prassi comune, ma va confermato su un iPhone reale.
- Si riemette da solo all'avvio e ogni 6 ore se:
  - mancano meno di 45 giorni alla scadenza;
  - chiave e certificato non corrispondono;
  - il certificato non è firmato dalla CA attuale;
  - l'IP del server è cambiato.
- Il nuovo certificato vale per le connessioni nuove, senza riavvio. Il telefono non nota nulla.
- Se il nuovo IP è fuori dalla rete della CA, il rinnovo si ferma con un errore nel log: serve una CA nuova sui telefoni.

**Preparazione sul server** (una volta, poi riavvio del gateway):

```
python localcamhub.py --data-dir <cartella dati> phone-ca --port 9444
```

- Crea `phone-ca.key`, `phone-ca.crt`, `phone.key` e `phone.crt` e scrive `phone_port` in `server.json`.
- Stampa l'indirizzo per i telefoni e l'impronta SHA-256 della CA.
- Rilanciato, non cambia la CA: aggiorna solo la porta e, se serve, il certificato del gateway.
- Va poi aperta **deliberatamente** la porta TCP 9444 in ingresso dalla LAN nel firewall del server. Il programma non tocca il firewall.
- Se la porta è occupata o in conflitto con le altre, il gateway parte lo stesso sulla 9443 e scrive l'errore nel log.

**Sul telefono** (il pannello *Notifiche sul telefono* mostra gli stessi passi):

1. Aprire `https://<IP>:9443/video.html`. L'avviso di certificato si supera *solo* per questo passaggio.
2. Scaricare `/phone-ca.crt` e confrontare l'impronta SHA-256 con quella stampata dal comando o mostrata sul PC del server. Il download passa da una connessione non ancora verificata, quindi il confronto è ciò che esclude una sostituzione in rete.
3. Installare la CA:
   - **iPhone e iPad.** *Impostazioni › Profilo scaricato › Installa*, poi *Impostazioni › Generali › Info › Impostazioni certificati › attendibilità totale* per «LocalCamHub CA telefoni…».
   - **Android.** *Impostazioni › Sicurezza › Crittografia e credenziali › Installa un certificato › Certificato CA*. I nomi dei menu cambiano tra produttori.
4. Aprire `https://<IP>:9444/video.html`. Su iPhone, aggiungerlo alla schermata Home da questo indirizzo e attivare le notifiche dall'icona.

**Rotte pubbliche in LAN**, senza sessione, perché servono prima che il telefono si fidi:

- `GET /phone-ca.crt`: solo il certificato pubblico in DER, `application/x-x509-ca-cert`;
- `GET /api/phone-ca`: indirizzo, porta e impronta.

**Revoca.** Non esiste una lista di revoca. Per ritirare la CA:

1. toglierla dai telefoni;
2. spostare a mano i quattro file `phone*`, con un comando mostrato e approvato;
3. rilanciare `phone-ca`, che ne crea una nuova da installare di nuovo.

**Copia di sicurezza.** `phone-ca.key` va trattato come `server.key`. Se va perso, la CA si rifà da capo e si reinstalla sui telefoni.

## 3. Come funziona

```
API v1 (movimento, targhe) ─┐
sonde stato/archivio/disco ─┴─> app['event_bus'] ──> push_notifications ──> regole ──> permessi ──> antirimbalzo
                                                            │                                              │
                                                            └──> push_channels (spenti)   push_sender (coda, retry, 410)
                                                                                                           │
                                                                          servizio push del browser <──────┘
```

Il bus è quello dell'API v1 (`api_v1.EventBus` in `app['event_bus']`, ramo `api-mcp`), concordato con quella sessione:

- **Movimento.** L'API v1 aggancia già `archive.on_motion_event` in `motion_recording` e pubblica `type: "motion"`. Questo ramo non aggiunge un secondo aggancio: c'è un solo attributo e l'ultimo vincerebbe.
- **Targhe.** L'API v1 legge le nuove righe della tabella `plates` e pubblica `type: "plate"` con `plate`, `confidence` e `event_id`. Nessun aggancio in `plate_recognition.py`. L'anteprima della targa si ricava da `plate_media` tramite `event_id`.
- **Letture del passato.** Quel bus riporta anche le letture delle ricerche su registrazioni passate (backfill, microSD). Per questo movimento e targhe più vecchi di 15 minuti (`MAX_EVENT_AGE`) non si notificano.
- **Ascolto.** Il servizio si iscrive con `bus.listeners.append(...)`, con un ascoltatore sincrono che avvia un task, e si toglie alla chiusura.
- **Senza API v1.** Se all'avvio `app['event_bus']` non esiste, `push_notifications.LocalBus` (stessa interfaccia: `listeners`, `publish`, `publish_threadsafe`) prende il suo posto. In quel caso arrivano solo gli eventi delle sonde di questo modulo.
- **Forma degli eventi** sul bus: `{type, time ISO UTC, camera: <id camera IP>, lens, label, ...}`.

### File nuovi

| File | Ruolo |
|---|---|
| `webpush_crypto.py` | RFC 8188/8291 e VAPID ES256 con `cryptography` (già dipendenza). Nessuna libreria aggiunta |
| `push_rules.py` | Validazione delle regole, fasce orarie, silenzio notturno, antirimbalzo con conteggio |
| `push_store.py` | Iscrizioni in `push_subscriptions.json` protetto, elenco dei servizi push ammessi, rinnovo con token |
| `push_sender.py` | Coda (massimo 500), 2 lavoratori, al massimo 3 tentativi (5 s, 30 s, 120 s, rispettando `Retry-After` fino a 10 min) |
| `push_notifications.py` | Rotte `/api/push/*`, valutazione dei permessi, sonde stato camere e archivio, anteprime |
| `push_channels.py` | Adattatori ntfy, Telegram, Pushover e webhook Home Assistant, tutti spenti |
| `site/push.js`, `site/sw.js`, `site/manifest.webmanifest`, `site/icon-192.png`, `site/icon-512.png` | Pannello "Notifiche sul telefono", service worker e PWA |
| `examples/push.ini.example` | Modello delle impostazioni: il `push.ini` reale non va nel repository |
| `phone_ca.py` | CA locale per i telefoni, certificato del gateway sulla porta `phone_port`, rinnovo, rotte `/phone-ca.crt` e `/api/phone-ca` (§2.5) |

### Punti di aggancio minimi nei file esistenti

| File | Modifica |
|---|---|
| `recording_routes.py` | `app['recording_recorder']=recorder`, per leggere lo stato della registrazione continua |
| `video_server.py` | Nuovi asset nella versione UI, rotte `/push.js`, `/sw.js`, `/manifest.webmanifest` e icone. `push_notifications.install(...)` dopo le targhe: all'avvio usa `app['event_bus']` se l'API v1 l'ha installato. `phone_ca.install(...)` per le due rotte pubbliche della CA |
| `localcamhub.py` | Comando `phone-ca`; in `serve` la seconda porta HTTPS con il certificato dei telefoni e il rinnovo ogni 6 ore; `check` richiede i file della CA se `phone_port` è impostata |
| `site/video.html` | `<link rel="manifest">`, icona Apple, `theme-color`, script `/push.js` |
| `tools/build_logo.py` | Genera anche le icone 192 e 512 |

`motion_recording.py` e `plate_recognition.py` non sono modificati.

Stato camere, errori di archivio e disco non richiedono agganci: `push_notifications` li osserva ogni 30 secondi.

- **Telecamera non raggiungibile.**
  - Sonda TCP sulla porta video ogni `probe_seconds`, solo se almeno un iscritto ha scelto questi avvisi.
  - Le sorgenti MediaMTX sono "on demand", quindi `ready` non indica lo stato della camera.
  - Servono due sonde fallite di fila prima dell'avviso.
- **Errore microSD.** Fine di un ciclo di copia con `errors > 0`.
- **Registrazione continua sospesa.** Stato `retry` da almeno `recording_error_seconds`.
- **Disco quasi pieno.**
  - `shutil.disk_usage` sulla cartella dell'archivio, sotto `disk_low_gb` o `disk_low_percent`.
  - Un solo avviso finché lo spazio non risale oltre la soglia più il 10%.

Le sonde pubblicano sullo stesso bus `camera_offline`, `camera_online`, `sd_error`, `recording_error` e `disk_low`. SSE e webhook dell'API v1 oggi espongono solo `motion` e `plate`: gli altri tipi non escono all'esterno finché l'API v1 non li aggiunge con i permessi per camera.

### Rotte (stessa origine, controllo Origin)

| Rotta | Chi | Scopo |
|---|---|---|
| `POST /api/push/state` | sessione autorizzata | Chiave pubblica VAPID, iscrizione di *questo* browser (l'endpoint viaggia nel corpo, mai nell'URL), telecamere consentite |
| `POST /api/push/subscribe` | sessione autorizzata, `consent: true` obbligatorio | Crea o aggiorna l'iscrizione con regole e nome del dispositivo |
| `POST /api/push/rules`, `/unsubscribe`, `/test` | solo il proprio PC e utente | Modifica, revoca, notifica di prova |
| `POST /api/push/renew` | service worker, con il token di rinnovo | `pushsubscriptionchange`: nuovo endpoint senza sessione aperta |
| `GET`/`POST /api/push/admin` | amministratori | Elenco delle iscrizioni (PC, utente, servizio, attiva sì/no), eliminazione, stato dei canali. Niente endpoint né chiavi |
| `GET /api/push/preview/{token}` | chi ha il link (scade dopo `preview_minutes`) | Anteprima JPEG ≤ 320×240. Permessi ricontrollati a ogni richiesta |

## 4. Regole per utente e dispositivo

Si impostano dal menu Funzioni › **Notifiche sul telefono**.

- **Telecamere.** Tutte quelle che l'utente può vedere, oppure un elenco.
- **Movimento.** Sempre oppure in una fascia oraria con giorni. Le fasce che attraversano la mezzanotte appartengono al giorno di inizio.
- **Targa riconosciuta.** Tutte, oppure solo un elenco di targhe di interesse. Il confronto avviene sul server e ignora spazi e trattini.
- **Telecamera** non raggiungibile o di nuovo raggiungibile.
- **Per gli amministratori:** errori di archivio, microSD o registrazione continua, e disco quasi pieno.
- **Silenzio notturno.** Gli eventi in quella fascia vengono scartati, non accodati.
- **Raggruppamento.** Al massimo una notifica per (dispositivo, camera, tipo) ogni N minuti, da 0 a 240.
  - Gli eventi soppressi sono contati e la notifica successiva riporta "altri N eventi raggruppati".
  - Il `tag` per camera e tipo fa sì che il telefono sostituisca la notifica precedente invece di accumularle.
- **Anteprima** (facoltativa, spenta di default).
  - Fotogramma ONVIF della camera, ridotto e senza metadati, servito dal gateway con un link a scadenza.
  - Per le targhe l'anteprima è il ritaglio della targa, quindi viene mostrata solo se è attivo anche il testo targa.
- **Testo targa** (spento di default). La targa è un dato personale e comparirebbe sulla schermata di blocco: senza questa opzione la notifica dice solo "Targa riconosciuta · camera".

Gli orari seguono l'orologio del server; il pannello mostra l'ora del server.

Un tocco sulla notifica apre `/video.html#lch-push&…` con tipo, camera, ora e id della lettura. Il frammento non contiene il testo targa e la pagina lo cancella subito dalla cronologia. La pagina dell'evento offre:

- "Apri gli eventi registrati" della camera;
- per le targhe, "Apri le targhe riconosciute". Lì valgono i permessi normali della sessione.

## 5. Permessi e revoca

L'iscrizione ricorda il soggetto che ha dato il consenso:

- il PC (`pc_id`);
- l'utente se ha fatto l'accesso;
- l'impronta della password, come le sessioni;
- se è un client desktop.

A ogni evento e **di nuovo subito prima di ogni tentativo di invio** il server ricostruisce una sessione sintetica e usa le stesse funzioni del registro accessi:

- `state`, `permits`, `plates_enabled`;
- `web_require_login`;
- il flag amministratore per gli eventi globali.

| Tipo di evento | Diritto richiesto |
|---|---|
| Movimento, stato camera | `view` sulla camera |
| Targa | Targhe abilitate più `recordings` sulla camera, come la cronologia targhe |
| Registrazione continua sospesa | Amministratore oppure `configure` sulla camera |
| microSD e disco | Solo amministratori |

Revocano subito, anche per i messaggi già in coda, per i nuovi tentativi e per i link di anteprima già inviati:

- PC o utente disabilitato;
- password cambiata;
- telecamera tolta dall'ACL;
- targhe disabilitate;
- utente non più amministratore;
- `web_require_login` attivato per un dispositivo senza utente;
- eliminazione dell'iscrizione dal pannello amministratore.

**Limite noto.** L'uscita dall'account sul telefono non revoca l'iscrizione: resta legata all'utente che l'ha creata. Per smettere di ricevere su quel telefono si usa "Disattiva su questo dispositivo", oppure un amministratore la elimina. Agganciare il logout richiederebbe di modificare `access_routes.py`, da valutare.

## 6. Coda, tentativi e pulizia

| Risposta del servizio push | Esito |
|---|---|
| 201/202/200 | consegnato; contatore errori azzerato |
| 404 / 410 | iscrizione scaduta (RFC 8030 §7.3), **rimossa** |
| 429, 5xx, errore di rete | nuovo tentativo, al massimo 3 in tutto, con permessi ricontrollati |
| 413, 400, 403 e altri 4xx | messaggio scartato; dopo 5 rifiuti consecutivi l'iscrizione è rimossa |

`TTL`:

- 1 ora per movimento e targhe;
- 6 ore per gli avvisi di stato.

`Urgency`:

- `high` per movimento e targhe;
- `normal` o `low` per gli altri.

`Topic` è un hash di tipo e camera: il servizio push sostituisce i messaggi non ancora consegnati.

## 7. Dati, file e log

| File (cartella dati, DACL come `server.key`) | Contenuto |
|---|---|
| `push_vapid.json` | Chiave privata VAPID P-256. Il file nasce vuoto e si protegge prima di scrivere la chiave. Mai nel repository: `.gitignore` e `tools/check_public_tree.py` lo bloccano |
| `push_subscriptions.json` | Endpoint, chiavi del browser, soggetto, regole, impronta del token di rinnovo (il token in chiaro sta solo nel telefono). Bloccato come sopra |
| `push.ini` | Impostazioni ed eventuali token dei canali esterni. È un `.ini`, quindi già escluso. Modello: [`examples/push.ini.example`](../examples/push.ini.example) |

I log riportano solo l'id interno dell'iscrizione e il nome del servizio (es. `fcm.googleapis.com`). Non compaiono mai:

- l'endpoint completo;
- le chiavi del browser;
- il testo targa.

## 8. Canali alternativi (spenti)

Si configurano in `push.ini` (vedi l’[esempio](../examples/push.ini.example)) e si attivano solo con `enabled = true`. Ognuno:

- filtra per `kinds` e `cameras`;
- ha il proprio antirimbalzo;
- non invia il testo targa salvo `include_plate_text = true`;
- fa al massimo 2 tentativi.

Non applicano i permessi per utente: vanno usati per il proprietario. Gli eventi predefiniti sono solo stato camere, archivio e disco.

- **ntfy.**
  - Sia il server pubblico sia un server proprio richiedono l'app ntfy sul telefono.
  - Su iPhone, con un server proprio, le notifiche istantanee passano dall'upstream ntfy.sh.
- **Telegram.** Bot di @BotFather e `chat_id` del destinatario.
- **Pushover.** Account, licenza e `app_token`/`user_key`.
- **Home Assistant.**
  - Webhook LAN di un'automazione che chiama `notify.mobile_app_<telefono>` (app companion, che supporta anche immagini e azioni).
  - La sessione `smart-home` lavora sull'integrazione: se pubblica entità o eventi propri, questo webhook può restare un ripiego o essere sostituito.

## 9. Decisioni per il proprietario

1. **Certificato sul telefono** (§2.1). La CA locale è pronta (§2.5). Restano da decidere:
   - quando lanciare `phone-ca` sul server e con quale porta (predefinita 9444);
   - l'apertura della porta nel firewall del server, solo dalla LAN;
   - chi conserva una copia di `phone-ca.key`;
   - la prova su un Android e un iPhone reali: installazione, attendibilità totale, vincoli di nome, IP nel SAN.

   In alternativa restano il dominio con certificato pubblico o la VPN con HTTPS.
2. **Contatto VAPID** (`subject` in `push.ini`). Viene inviato a Google, Apple e Mozilla in ogni firma. Il valore predefinito `mailto:localcamhub@localcamhub.invalid` è un segnaposto: Apple potrebbe rifiutare un contatto non valido, da provare su un iPhone reale.
3. **Uscita firewall del server** verso i servizi push di §2.2.
4. **Accesso da fuori casa** (VPN) per aprire video e anteprime.
5. **Canali esterni.** Se attivarne uno, quale, con quale account e per quali eventi. Oggi sono tutti spenti e nessun account è stato creato.
6. **Logout sul telefono.** Se debba revocare l'iscrizione (§5).

## 10. Test

- `test_push_notifications.py`:
  - vettori RFC 8291 Appendice A e RFC 8188 §3.1;
  - VAPID e chiavi protette;
  - regole, fasce e antirimbalzo;
  - servizi push ammessi;
  - coda con servizio push finto su `127.0.0.1` che decifra e verifica la firma: 201, 404/410, 429/5xx, rifiuti, revoca prima dell'invio e tra un tentativo e l'altro;
  - rotte con consenso, Origin, isolamento tra dispositivi, ACL, password cambiata, targhe e testo targa, anteprime revocabili e a scadenza;
  - sonde camere, archivio e disco solo per amministratori;
  - rinnovo;
  - eventi dal bus in forma API v1, anche da thread, riuso del bus già installato senza toccare `on_motion_event`;
  - anteprima targa da `event_id`, eventi vecchi ignorati;
  - adattatori spenti e filtrati.
- `test_phone_ca.py`:
  - radice con vincoli critici e chiavi protette prima della scrittura;
  - requisiti del certificato del gateway e catena verificata;
  - vincoli che respingono IP fuori LAN e nomi DNS reali, con controllo positivo;
  - nessuna sovrascrittura, loopback e porte in conflitto rifiutati;
  - rinnovo per scadenza, chiave diversa e IP cambiato;
  - handshake TLS reale su loopback con un client che si fida solo della CA;
  - rotte pubbliche senza chiavi;
  - comando `phone-ca` idempotente.
- `test_push_ui.js`:
  - service worker: notifica, link sicuro, anteprima, tocco, rinnovo;
  - pannello: consenso obbligatorio, permesso negato, iPhone fuori dalla schermata Home, lettura delle regole, eventi solo per amministratori, pagina dell'evento, passi per la CA locale (Android, iPhone, nascosti sull'indirizzo già attendibile).
- Nessun test contatta Google, Apple, Mozilla o servizi esterni.

## Fonti

- RFC 8030, *Generic Event Delivery Using HTTP Push*: https://www.rfc-editor.org/rfc/rfc8030
- RFC 8291, *Message Encryption for Web Push* (Appendice A usata nei test): https://www.rfc-editor.org/rfc/rfc8291
- RFC 8292, *VAPID*: https://www.rfc-editor.org/rfc/rfc8292
- RFC 8188, *Encrypted Content-Encoding for HTTP* (§3.1 usata nei test): https://www.rfc-editor.org/rfc/rfc8188
- WebKit, *Web Push for Web Apps on iOS and iPadOS* (iOS 16.4, schermata Home, gesto utente, `*.push.apple.com`): https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/
- Apple, *Sending web push notifications in web apps and browsers* (nessuna iscrizione al Developer Program, uscita verso `*.push.apple.com`): https://developer.apple.com/documentation/usernotifications/sending-web-push-notifications-in-web-apps-and-browsers
- Apple, *Trust manually installed certificate profiles in iOS, iPadOS, and visionOS*: https://support.apple.com/102390
- Apple, *Requirements for trusted certificates in iOS 13 and macOS 10.15* (SHA-2, SAN, `serverAuth`, al massimo 825 giorni): https://support.apple.com/en-us/103769
- Apple, *About upcoming limits on trusted certificates* (398 giorni solo per le radici preinstallate, non per quelle aggiunte dall'utente): https://support.apple.com/en-us/102028
- RFC 5280 §4.2.1.10, *Name Constraints*: https://www.rfc-editor.org/rfc/rfc5280#section-4.2.1.10
- RFC 6761, nomi riservati (`.invalid`): https://www.rfc-editor.org/rfc/rfc6761
- Apple Developer Forums, interruttore di attendibilità mancante su iOS 18: https://developer.apple.com/forums/thread/764673
- Chromium, *Chrome Root Store FAQ* (certificati gestiti localmente, anche su Android): https://chromium.googlesource.com/chromium/src/+/main/net/data/ssl/chrome_root_store/faq.md
- Android Developers Blog, *Changes to Trusted Certificate Authorities in Android Nougat*: https://android-developers.googleblog.com/2016/07/changes-to-trusted-certificate.html
- Mock Service Worker, *Using local HTTPS* (service worker e certificati non attendibili): https://v1.mswjs.io/docs/recipes/using-local-https
- code-server, issue 5671 (service worker rifiutato con certificato autofirmato): https://github.com/coder/code-server/issues/5671
- ntfy, *Known issues* e configurazione (upstream per iOS, Web Push del server): https://docs.ntfy.sh/known-issues/ e https://docs.ntfy.sh/config/
- Pushover, *Message API*: https://pushover.net/api
- Telegram, *Bot API* (`sendMessage`): https://core.telegram.org/bots/api
- Home Assistant Companion, *Notification attachments*: https://companion.home-assistant.io/docs/notifications/notification-attachments
