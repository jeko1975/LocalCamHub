# Aggiungere una telecamera IP

Apri **Configura telecamere** come amministratore dal browser sul server e scegli **Cerca nella rete locale**. Hai tre strade: l'aggiunta guidata con l'account locale, l'aggiunta guidata con la foto del QR oppure i campi manuali. Nessuna di queste salva qualcosa finché non confermi.

## Ricerca nella rete locale

La ricerca usa tre metodi insieme e mostra una sola riga per dispositivo:

- **ONVIF WS-Discovery**, su UDP 3702;
- **SADP**, la richiesta di inventario di Hikvision ed EZVIZ su UDP 37020, gruppo multicast 239.255.255.250. Funziona anche su Windows perché usa UDP e non i pacchetti di livello 2;
- **Ricerca estesa**, facoltativa: prova la connessione TCP alle porte 554 e 2020.

Per ogni riga sono indicati IP, MAC, modello, firmware, numero di obiettivi e porte. Il seriale serve solo ad abbinare la foto del QR e non compare in tabella.

Limiti, invariati:

- solo la rete del server configurata;
- vale l'indirizzo da cui arriva la risposta, che deve coincidere con quello dichiarato nella risposta stessa;
- vale solo una risposta che riporta l'identificativo di questa ricerca;
- nessun indirizzo fornito dal dispositivo viene seguito;
- **Interrompi ricerca** o la chiusura della finestra fermano tutto.

Le richieste vengono ripetute due volte, a un secondo di distanza, perché alcune telecamere rispondono solo alla seconda. Della SADP si invia solo l'inventario (`inquiry`). Mai attivazione, ripristino della password o modifica della rete. Una telecamera già configurata riporta **Già configurata**. Una non ancora attivata riporta **Da attivare con l'app del produttore**.

## Aggiunta guidata con l'account locale

1. Scegli **Configura automaticamente** sulla riga della telecamera.
2. Inserisci utente e password dell'**account locale**. Su EZVIZ l'utente è di solito `admin`. La password, se non l'hai cambiata, è il codice di verifica di 6 lettere sull'etichetta. Su Tapo serve l'**Account telecamera** dell'app (Impostazioni → Impostazioni avanzate → Account telecamera), non il TP-Link ID.
3. Premi **Rileva configurazione**. Il server prova, solo in lettura:
   - il login nativo sulla porta 8000, con la lettura di modello, firmware, numero di obiettivi, stato della microSD e capacità dichiarate;
   - ONVIF: informazioni del dispositivo, profili e indirizzi dei flussi;
   - RTSP, con una richiesta `DESCRIBE` sui percorsi principale e secondario di ogni obiettivo. Per EZVIZ e Hikvision sono `/Streaming/Channels/N01` e `N02`; per Tapo `/stream1` e `/stream2`; per le altre si usano quelli dichiarati da ONVIF.
4. Il riepilogo mostra:
   - un'anteprima di ogni obiettivo: istantanea ONVIF oppure un fotogramma del flusso secondario;
   - modello, tipo, firmware, porte e percorsi verificati;
   - le funzioni dichiarate: microSD, PTZ, rilevamento del movimento, audio;
   - un nome proposto.

   Puoi cambiare il nome e scegliere **Qualità ridotta**, il flusso secondario consigliato per la griglia, oppure **Alta qualità**.
5. **Conferma e salva** registra la telecamera come il normale **Salva telecamera**. **Modifica nei campi** copia i dati nel modulo manuale. **Annulla** non salva nulla.

Le funzioni sono quelle dichiarate dalla telecamera: la disponibilità reale si verifica nell'uso. Per una telecamera già configurata, **Rileva di nuovo (anteprima)** usa la password salvata se lasci il campo vuoto. Il server non restituisce mai la password. Nome, nota, modalità video e abilitazione restano quelli salvati finché non li cambi.

Errori in chiaro:

| Errore | Cosa significa |
| --- | --- |
| Credenziali rifiutate | Utente o password errati. Il server non prova altri canali con la stessa password. |
| La telecamera ha interrotto l'accesso | Il protocollo nativo non distingue un account bloccato da un disturbo di rete. Attendi qualche minuto prima di riprovare. |
| Tentativi sospesi | Dopo tre rifiuti in 30 minuti per lo stesso indirizzo il server smette di provare. Così una serie di password sbagliate non arriva al blocco dell'account sulla telecamera. Il conteggio è solo in memoria. |
| Porta chiusa / servizio RTSP disattivato | Attiva RTSP o ONVIF nell'app del produttore. |
| Non raggiungibile | La telecamera è spenta o fuori dalla rete del server. |

## Aggiunta guidata con la foto del QR

Scegli **Leggi foto QR** e una foto PNG, JPEG o WebP fino a 8 MB. Il browser la legge sul PC, anche senza il lettore QR di Windows, con il componente incluso nel pacchetto e senza CDN. La foto non viene mai caricata sul server e il QR non va nelle preferenze.

- **Etichetta EZVIZ/Hikvision**. Contiene di solito un dominio, il seriale breve di 9 caratteri, il codice di verifica di 6 lettere maiuscole e il modello. L'ordine non è documentato, quindi il lettore riconosce ciascuna parte dalla sua forma.
  - Il seriale viene abbinato alla telecamera trovata con la SADP: il seriale lungo SADP termina con il seriale breve. Se la ricerca non è stata ancora fatta, parte da sola.
  - Il codice di verifica **non** viene inserito da solo. Il pannello guidato chiede **Usa il codice di verifica come password**: su EZVIZ è spesso la password predefinita dell'account locale `admin`. Resta solo nel modulo, viene usato soltanto da **Rileva configurazione** e si salva solo con **Conferma e salva**.
  - È l'unica eccezione, esplicita e confermata dall'utente, alla regola "il QR non importa credenziali".
- **QR con un indirizzo privato o un modello** (JSON o URL). Precompila modello e indirizzo come prima.
- **URL RTSP esplicito**. Può compilare l'account locale, mantenuto solo nel modulo fino al salvataggio. Chiudere la finestra cancella la password.
- **Mai usati**:
  - i QR Wi-Fi (`WIFI:…`), compreso quello che l'app EZVIZ mostra alla telecamera durante la configurazione;
  - password Wi-Fi, codici di aggiunta e credenziali TP-Link ID, che non sono l'account della telecamera.

  Le Tapo non stampano l'account locale nel QR: usa l'Account telecamera dell'app.

## Inserimento manuale

Compila i campi, premi **Prova collegamento**, controlla il risultato e poi **Salva telecamera**. Per più obiettivi separa i percorsi con una virgola. Per Tapo **Alta qualità** usa `/stream1` e **Qualità ridotta** `/stream2` sullo stesso obiettivo.

## Verifica

Le prove automatiche usano solo dati sintetici, senza foto reali, seriali o codici veri:

- risposte SADP e ONVIF (`tests/test_camera_discovery.py`);
- autoconfigurazione con sonde simulate (`tests/test_camera_autoconfig.py`);
- interfaccia, con un QR d'etichetta sintetico (`tests/js/test_camera_enrollment.js`, `tests/fixtures/test_qr_label_fixture.json`).

Il 2026-11-27 la ricerca e l'anteprima sono state provate in sola lettura sulla rete del proprietario, senza salvare nulla.

- La ricerca ONVIF + SADP ha trovato 11 telecamere EZVIZ su 11 (C6N, H8c, C90), con MAC, seriale, firmware e numero di obiettivi.
- L'anteprima su una C6N e su una C90 già configurate ha proposto gli stessi percorsi in uso (`/Streaming/Channels/102` e `…/102, …/202`), con microSD, PTZ, audio e istantanea.
- Non è stato provato:
  - il caso di credenziali errate, che userebbe un tentativo sull'account di una telecamera in produzione;
  - Tapo, assente nella rete.

Fonti:

- [EZVIZ: dove trovare il codice di verifica](https://support.ezviz.com/faq/article/Where-to-find-the-EZVIZ-device-verification-code);
- [EZVIZ: il codice di verifica come password admin per la LAN](https://support.ezviz.com/faq/article/What-to-do-if-the-app-says-Incorrect-username-or-Password-when-using-the-LAN-Live-View-feature);
- [EZVIZ: password per RTSP, SDK e ONVIF](https://m-support.ezviz.com/faq/article/How-should-I-set-the-login-password-for-local-connectivity-features-supported);
- [Hik-ProConnect: seriale breve e seriale lungo](https://isa.hik-proconnect.com/add_device_help/index.html);
- [hiktools, formato SADP](https://github.com/MatrixEditor/hiktools/tree/ae0a8e37ec0709340298f68d93a66c66476b1ed4), letto come testo, nessun codice copiato;
- [TP-Link: Account telecamera, porte, flussi e limiti RTSP/ONVIF](https://www.tp-link.com/uk/support/faq/4465/);
- [jsQR upstream e licenza](https://github.com/cozmo/jsQR/tree/8e6a036beafa7053dd44b1b76ac578d22b1b3311).
