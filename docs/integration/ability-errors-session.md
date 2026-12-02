# Capacità, errori e sessione nativi per `camera_control`

Stato al 2026-11-27: **predefinito per image (obiettivo 1), encoding, speaker e recording**
(`camera_control.NATIVE_DEFAULT_GROUPS`, vedi "Nativo predefinito" in `SDK_COVERAGE.md`); osd e
motion restano sull'SDK. Testo originale: candidato privato, non agganciato; `camera_control.run`
usava l'SDK per impostazione predefinita e `camera_native_settings.session` quando il test
passava `_native_settings=True`. Nessuno dei moduli qui descritti è importato dal
codice di produzione finché non si applica il diff 1.

Moduli nuovi (nessuna libreria proprietaria, nessun accesso di rete proprio):

| Modulo | Cosa fa |
| --- | --- |
| `camera_native_ability.py` | GET capacità `0x11000` con gli stessi esiti di `camera_control.ability()` dell'SDK |
| `camera_native_errors.py` | tabella esiti nativi → messaggi italiani e classe (ripetibile o no) del percorso SDK |
| `camera_native_control_session.py` | `session(row)` sostitutivo di `camera_native_settings.session`, con `ControlSession` e `ControlSettings` |
| `native_control_test_support.py` | telecamera finta su TCP `127.0.0.1` e SDK finto in memoria, solo per i test |

Test: `test_native_ability.py` (13), `test_native_errors.py` (13),
`test_native_control_session.py` (11, di cui uno `expectedFailure` che documenta il diff 3b).

## Funzioni da chiamare

- `camera_native_control_session.session(row)` → `(ControlSettings, 0, first, count)`;
  stessa tupla e stessa scadenza di 80 s di `camera_native_settings.session`.
- `ControlSettings.read_blob(group, channel)` → vista ABI, oppure `None` se la
  telecamera risponde "non supportato" (stato wire 13), come l'SDK con 23/17.
- `ControlSettings.ability(code, root, channel)` → albero XML o `Element('unavailable')`,
  in cache per sessione (osd e motion fanno una sola richiesta).
- `ControlSettings.write_blob(...)` → come `Settings.write_blob`, ma la conferma assente
  mostra il messaggio SDK del salvataggio rifiutato; mai ripetuto.
- `camera_native_ability.ability(device, code, root, channel, cache=None)`,
  `parse(data, root)`, `request(code, root, channel)`, `exchange(device, command, tail, context)`.
- `camera_native_errors.translate(error, context)`, `login_error(error, credentials_sent=...)`,
  `status_outcome(status, returned, context)`, `sdk_outcome(code, context)`, `reason(error)`.

## 1. Capacità (`GetDeviceAbility`)

Le tre richieste di `camera_control.group_state` sono: codice 9 `CAMERAPARA` (image),
8 `AudioVideoCompressInfo` (encoding), 14 `VideoPicAbility` (osd/motion). La coda nativa
è il codice in network order seguito dalla **stessa XML** inviata all'SDK (verificato
byte per byte per le tre radici e per due obiettivi).

`docs/camera-capability-audit.json` non contiene queste tre radici (solo Basic, Network,
PTZ, Record, Event, Vca). Le fixture sono quindi sintetiche, costruite sui soli nodi
che `schema()` legge (`Min`/`Max`, attributi `min`/`max`, `Range`, `Grid`,
`VideoResolutionEntry`…) nello stile di quell'audit, con differenze plausibili per
C6N, H8c e C90 (due obiettivi). Su queste fixture:

- albero nativo == albero SDK (`ET.tostring`), anche con prefisso binario e NUL finali;
- `schema()` produce campi, vincoli (`constraints` main/sub), opzioni, min/max identici
  per image, osd, motion, encoding sui tre modelli;
- `camera_control.run(read)` completo via TCP loopback == percorso SDK finto per C6N,
  H8c, C90 obiettivo 1 e 2 (esclusa la `revision`, che per costruzione è lo SHA-256
  del formato wire invece che dell'ABI).

Sui casi di successo `Settings.ability()` esistente dà già lo stesso albero. Le
correzioni di `camera_native_ability` riguardano gli esiti d'errore:

| Caso | SDK (oggi) | `Settings.ability` attuale | `camera_native_ability` |
| --- | --- | --- | --- |
| non supportato (SDK 17/23/1000; wire 13, e 17/23/1000 come in `camera_native_network`) | gruppo *non disponibile* | `RecordingError` → gruppo in *errori* | *non disponibile* |
| rete (timeout, chiusura, invio, connessione) | `RetryableRecordingError` "Lettura capacità…", gli altri gruppi proseguono | `NativeNetworkError` interrompe tutta la lettura con un testo "SD" | come SDK |
| stato sconosciuto / parola di risposta ≠ 0 | `RecordingError` "Lettura capacità…" | `RecordingError` con altro testo | come SDK |
| XML illeggibile, DTD, > 1 MiB | *non disponibile* | *non disponibile* | *non disponibile* |
| radice XML diversa | accettata | *non disponibile* | *non disponibile* (divergenza voluta, coperta da test) |
| canale fuori 1..64 | dipende dalla telecamera | inviato | rifiutato prima della rete |

## 2. Mappa degli errori

Oggi l'utente vede un messaggio fisso per contesto; il codice `NET_DVR_GetLastError`
decide solo se il lavoro si ripete (`sd_recordings.sdk_error`: 5, 7, 8, 9, 10, 11, 14,
72, 73 ripetibili) o se il gruppo è "non disponibile" (23/17 in lettura, 17/23/1000
nelle capacità).

| Contesto | Messaggio (identico al percorso SDK) |
| --- | --- |
| configurazione riga | Accesso SD non configurato correttamente. |
| login | Accesso SD non riuscito: controllare collegamento e credenziali. |
| lettura gruppo | Lettura impostazioni non riuscita: riprovare. |
| capacità | Lettura capacità temporaneamente non disponibile: riprovare. |
| salvataggio | La telecamera ha rifiutato il salvataggio. Rileggere i valori prima di riprovare. |

| Esito nativo | Riconosciuto da | Codici SDK equivalenti | Ripetibile |
| --- | --- | --- | --- |
| `auth_failed` | sessione nulla, sfida non decifrabile, risposta corta | 1 | no |
| `user_locked` | **non distinguibile** da `auth_failed` | 153 | no (stesso messaggio) |
| `network_timeout` | scadenza 80 s o 8 s senza dati | 10, 14 | sì |
| `connection_unavailable` | connessione TCP 8000 fallita | 7, 72 | sì |
| `connection_closed` / `network_read` | la telecamera chiude / errore di ricezione | 9, 73 | sì |
| `network_send` | errore di invio | 8 | sì |
| `invalid_data` | intestazione o blocco fuori formato | 11 | sì |
| `not_confirmed` | stato wire ≠ 1, parola di risposta ≠ 0, conferma SET assente | (altri codici) | no |
| `unsupported` | stato wire 13 senza dati | 23, 17 (e 1000 per le capacità) | gruppo non disponibile |
| `invalid_channel` | canale fuori 1..64, controllo locale | 4 | no |
| `unsupported_lenses` | login con primo canale/obiettivi fuori limite | nessuno (l'SDK accetta) | no, testo nativo invariato |

Regola aggiunta: un errore di rete **dopo l'invio delle credenziali** non si ripete
da solo. Il protocollo nativo non distingue una telecamera che chiude o tace dopo una
password errata da un guasto di rete; tre tentativi automatici potrebbero bloccare
l'utente. L'SDK non ripete mai il codice 1. Costo: un vero guasto di rete in quel
punto richiede un nuovo tentativo manuale.

Un salvataggio con conferma assente oggi nativo dice "Salvataggio inviato: rileggere…";
con la tabella mostra il testo SDK del salvataggio rifiutato. Entrambi chiedono di
rileggere e nessuno dei due ripete il SET.

## 3. Sessione

| Aspetto | SDK (`sd_recordings.session`) | Nativo (`camera_native.Session`) | Con `ControlSession` |
| --- | --- | --- | --- |
| primo canale / obiettivi | `info[53] or 1`, `max(1, info[52])` (struttura SDK), nessun limite | `info[54]`, `info[53]` (risposta wire), errore se fuori 1..64 / 1..4 | come nativo; testo non tradotto |
| scadenza | timeout SDK 4 s connessione, 15 s ricezione; worker 90 s | 80 s per l'intera sessione, 8 s senza dati | 80 s |
| password errata | errore 1, non ripetuto | `NativeError` → non ripetuto, testo diverso | testo SDK, non ripetuto |
| utente bloccato | errore 153, non ripetuto | indistinguibile da password errata | testo SDK, non ripetuto |
| chiusura dopo le credenziali | dipende dal codice | ripetibile (fino a 3 tentativi) | non ripetuto |
| chiusura a metà lettura | gruppo in *errori*, gli altri proseguono | tutta la lettura fallisce con testo "SD" | come SDK |
| keepalive | thread interno dell'SDK | nessuno; ogni comando su una connessione TCP nuova con lo stesso id di sessione | invariato |
| logout | sempre `NET_DVR_Logout` | saltato se la scadenza è già passata | 2 s di margine propri: logout inviato |
| riuso | un `uid` per `with` | oggetto monouso: dopo `close` password cancellata, `command` rifiuta | invariato; ogni `run` apre e chiude la propria sessione |

`camera_native_auth.auth_word` è usato anche dalla telecamera finta per verificare la
parola di autenticazione di ogni comando: il test conferma coerenza interna, non
un'equivalenza indipendente con il firmware.

## Aggiornamento 2026-11-27: diff applicati

- Diff 1 applicato: `camera_control` importa `camera_native_control_session.session` come
  `settings_session`; dal 2026-11-27 lo usa il default per i gruppi di `NATIVE_DEFAULT_GROUPS`
  e `run(..., _native_settings=True)` per tutti.
- Diff 3a applicato in `camera_native.Session.close`: il logout ha 2 s di margine propri anche a
  scadenza superata (test `test_plain_native_session_logs_out_even_after_its_deadline`).
- Diff 3b applicato in `camera_native.Session.login`: una disposizione degli obiettivi rifiutata
  chiude la sessione gia' aperta; il test `expectedFailure` e' ora un test normale.
- Diff 3c **non** applicato: gli offset 53/54 della risposta di login restano da confrontare
  fisicamente con 52/53 della struttura SDK.
- Diff 2 superato dal diff 1.
- `ControlSettings.write_blob` traduce nel testo SDK del salvataggio rifiutato ogni SET inviato
  senza conferma positiva riconosciuta (`native_outcome == 'not_confirmed'`, impostato da
  `camera_native_settings.save_error` per ciascuna apply), non piu' solo il vecchio testo del
  percorso generico, che non esiste piu'.
- Le fixture della telecamera e dell'SDK finti hanno ora la forma misurata delle GET reali
  (parole di dimensione, riservati a zero) e l'SDK finto restituisce per `encoding` la vista
  SDK verificata: prima `compresscfg_v30.sdk_view` rifiutava i blob casuali e i test di parita'
  fallivano per un difetto della fixture, non del codice.
- I controlli "SDK caricato" dei test ora bloccano `sd_recordings_sdk.library`/`session`, dove
  vivono dopo la separazione dell'adattatore SDK (`no_vendor_sdk`): il patch su `sd_recordings`
  da solo non raggiungeva piu' le chiamate interne.

## Diff di aggancio proposti (testo originale; 1, 3a e 3b applicati il 2026-11-27)

### Diff 1 — `camera_control.py`: usare la sessione tradotta

```diff
-from camera_native_settings import session as settings_session
+from camera_native_control_session import session as settings_session
```

Il cambio del default di produzione e' stato deciso il 2026-11-27 per image (obiettivo 1),
encoding, speaker e recording ("Nativo predefinito" in `SDK_COVERAGE.md`).

### Diff 2 — `camera_native_settings.py` (alternativa minima al diff 1, solo capacità)

```diff
     def ability(self,code,root,channel):
-        key=(code,root,channel)
-        if key in self.capabilities:return self.capabilities[key]
-        ...
-        self.capabilities[key]=tree;return tree
+        from camera_native_ability import ability
+        return ability(self.device,code,root,channel,cache=self.capabilities)
```

Da solo non porta lo stato 13 di `read_blob` a "non disponibile" né traduce i messaggi
di login: per quello serve il diff 1.

### Diff 3 — `camera_native.py`

a) logout anche a scadenza superata (già applicato in `ControlSession.close`):

```diff
     def close(self):
         if self.session_id:
+            # Logout budget of its own: an expired deadline must not orphan the device session.
+            self.deadline=max(self.deadline,time.monotonic()+2)
             try:
```

b) liberare la sessione se il login rifiuta la disposizione degli obiettivi
(test `expectedFailure` in `test_native_control_session.py`; diventerà un successo
inatteso, da trasformare in test normale, quando il diff è applicato):

```diff
             first,count=info[54],info[53]
-            if not 1<=first<=64 or not 1<=count<=4:raise NativeError('Obiettivi SD non supportati dalla telecamera.')
-            self.session_id=info[:4];self.seed=seed;self.key=challenge;self.first=first;self.count=count
+            self.session_id=info[:4];self.seed=seed;self.key=challenge
+        if not 1<=first<=64 or not 1<=count<=4:
+            self.close();raise NativeError('Obiettivi SD non supportati dalla telecamera.')
+        self.first=first;self.count=count
         return self
```

c) facoltativo, solo dopo verifica fisica degli offset: `first=info[54] or 1` e
`count=max(1,info[53])` come l'SDK. Non proposto come diff applicabile finché gli
offset 53/54 della risposta wire non sono confrontati con 52/53 della struttura SDK.

### `camera_native_auth.py`

Nessuna modifica necessaria.

## Da verificare fisicamente (solo letture, prima la telecamera indicata dal proprietario)

1. XML reali di `CAMERAPARA`, `AudioVideoCompressInfo`, `VideoPicAbility` su C6N, H8c,
   C90 (obiettivo 1 e 2): confrontare `schema()` SDK e nativo, salvando solo l'esito
   del confronto e i nomi dei nodi, mai i valori.
2. Stato wire di una capacità non supportata: 13 è stato visto solo su GET1004 (C90),
   GET1286 e `device_info`; 17/23/1000 sono un precedente non osservato.
3. Risposta della telecamera a password errata e a utente bloccato (sessione nulla,
   chiusura o stato), soglia di blocco; confermare che non partono ripetizioni.
4. Offset di primo canale e numero obiettivi nella risposta di login (C90: 2 obiettivi).
5. Durata della sessione sulla telecamera senza keepalive e logout dopo una scadenza.
6. Stato wire per un canale non valido (per esempio obiettivo 3 su C90).
7. Nessuna scrittura: i salvataggi restano coperti dai test sintetici degli altri gruppi.
