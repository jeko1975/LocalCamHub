<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Integrazione nativa: OSD e rilevamento movimento (GET1002 / SET1003)

Gruppi `osd` ("Nome, data e sovrimpressioni") e `motion` ("Rilevamento movimento").
Condividono lo stesso blob: GET `0x110010` (SDK 1002) e SET `0x110011` (SDK 1003),
1968 byte sul filo, vista ABI da 7752 byte. Stato: **lettura e scrittura native
pronte nel sorgente, scrittura fisica non ancora provata sulle camere**. La
produzione usa ancora l'SDK.

## Funzione da chiamare

```python
camera_native_piccfg_set.apply(device, channel, group, wire, revision, before, after, *, _allow_write=True)
```

- `device`: `camera_native.Session` già autenticata (usa `command()` e `wire()`).
- `channel`: 1 o 2 (gli unici canali misurati sull'SDK). Gli altri vengono rifiutati.
- `group`: `'osd'` o `'motion'`.
- `wire`: i 1968 byte GET da cui è stata costruita la vista; `revision` è il loro sha256.
- `before`: la vista decodificata dal pannello (`camera_native_settings.view('osd', wire)`,
  cioè `current['_raw']`, oppure `camera_native_piccfg_v30.sdk_view(wire)`).
- `after`: la stessa vista con le modifiche scritte da `camera_control.encode`.

Senza `_allow_write=True` (esattamente `True`) solleva `PhysicalWriteBlocked` prima di
leggere gli argomenti. Nessuna rotta HTTP né richiesta del worker passa questo argomento.

Esito: in caso di successo verificato restituisce un dizionario senza valori configurati
(`verified`, `changed_fields`, `set_requests_sent`, `write_completion`, `new_revision`, ...).
Altrimenti solleva una sottoclasse di `PictureWriteError` con messaggio in italiano e
`outcome`:

| Eccezione | Significato | Byte SET inviati |
|---|---|---|
| `WriteRefused` / `RevisionChanged` | rifiuto locale, revisione cambiata, GET preliminare fallito | nessuno |
| `UncertainOutcome` | ACK non misurato, EOF, ACK troncato, timeout o errore di rete dopo l'invio | 1 |
| `CameraRejected` | ACK negativo completo misurato (`observed_SDK_error` 9 o 2) | 1 |
| `VerificationFailed` | ACK positivo ma la rilettura non conferma; `outcome['restore']` dice se il ripristino è riuscito | 1 o 2 |

## Garanzie

1. Rilegge con GET e rifiuta se i byte differiscono da `wire`.
2. Il payload viene da `encode_settings_payload`, identico byte per byte all'SDK
   originale su tutte le 11 fixture misurate (più il rifiuto di dimensione 7751 → errore SDK 17).
   Per le regioni che il SET misurato non copre usa l'inverso della vista GET1002, che a sua
   volta è identica all'SDK su C6N, H8c e C90 (`DERIVED_WIRE_RANGES`). I byte che il GET
   ignora vengono inviati a zero, come ha fatto l'SDK in ogni profilo.
3. Un solo invio, nessun nuovo tentativo.
4. Accetta come positivi solo gli ACK misurati (16 byte status1/returned0 e 17 byte
   status1/returned99/`7F`); tutto il resto è esito incerto da rileggere.
5. Rilegge e confronta tutti i campi del pannello di **entrambi** i gruppi (il blob è
   condiviso): i campi cambiati devono valere quanto richiesto, gli altri restare invariati.
6. Se la rilettura non torna e lo stato della camera differisce dall'originale, fa un solo
   SET di ripristino con la vista originale (stesso serializzatore), lo rilegge e lo riporta.

Rifiuta prima di inviare: canali diversi da 1 e 2, modifiche fuori dai campi del gruppo,
codici fuori dalle opzioni del pannello, orari non validi o sovrapposti, griglia non binaria,
nome non terminato o con caratteri di controllo, coordinate (anche quelle attuali) fuori da
0..704 × 0..576, padding non nullo, regione allarme riservata diversa da zero/`A5`, coda
diversa da zero/`5A`.

## Aggiornamento 2026-11-27: aggancio applicato

`_write_picture` per `osd` e `motion`: dopo il SET entrambe le revisioni in cache sono scartate, come nel diff proposto; `PictureWriteError` e gli errori di politica diventano `RecordingError`.

Comune a tutti i gruppi: `camera_native_settings.Settings.write_blob` instrada ogni gruppo alla
sua apply protetta (`WRITERS`); il vecchio percorso generico che rimandava il blob GET con i soli
campi cambiati non esiste piu'. `Settings` nasce solo dalle sessioni native e `write_blob` lo
chiama solo `camera_control.save_group`, quindi le apply si raggiungono solo da
`camera_control.run`. Dal 2026-11-27 ("Nativo predefinito" in `docs/SDK_COVERAGE.md`) la via
si sceglie per gruppo con la costante `camera_control.NATIVE_DEFAULT_GROUPS` (image sul primo
obiettivo, encoding, speaker, recording); osd e motion restano sull'SDK. osd e motion restano
sull'SDK: la SET1003 della C6N 1Q5 spegne il collegamento movimento -> registrazione (anche con
l'SDK) e manca la protezione sui byte cambiati fuori dai campi del pannello.
Nessuna rotta HTTP, campo del worker o impostazione cambia la via (`test_native_write_gate.py`);
`_native_settings=True`/`False` forza tutto sul nativo o sull'SDK solo per gli strumenti di prova.
Un SET inviato senza conferma positiva riconosciuta (incerta o negativa misurata) mostra il testo
fisso dell'SDK "La telecamera ha rifiutato il salvataggio. Rileggere i valori prima di riprovare."
e non si ripete; rifiuti locali e riletture diverse tengono il proprio messaggio italiano (i testi
interni in inglese delle politiche diventano "Versione dei parametri non compatibile: nessuna
modifica eseguita.").

Conferma (ACK) della prova fisica di ottobre: la build di prova accettava la risposta con seconda
parola e stato a 1 (lettura di `Wire.frame`; dimensione, quarta parola e dati non erano
controllati e nessun byte e' stato conservato). La forma `(16, 1, 1, 0)` senza dati e' gia' una
forma positiva misurata di ogni apply (seconda parola opaca): la telecamera finta dei test usa
proprio questa conferma (`native_control_test_support.PHYSICAL_ACK`) e i sei gruppi fanno
modifica, rilettura e ripristino esatto (`test_native_settings.AllFamilies`). Senza evidenza
restano incerte: risposta di sola intestazione con dimensione 0, quarta parola non nulla, dati.
La prima scrittura fisica di ogni gruppo deve annotare la forma dell'ACK.

## Protezione osd/motion (2026-11-27)

Sulla C6N CS-C6N-R200-1Q5WFL ogni SET1003, nativo o SDK, spegne `byRelRecordChan[0]` (filo
GET1002: bit 0 del byte 1624) e un nuovo SET1003 non lo riporta. La apply nativa non cambia: lo
segnalava gia' in `other_ABI_bytes_differing` ma rispondeva "verificate". La protezione sta in
`camera_control.save_group` e vale per entrambe le vie (dettagli in `docs/SDK_COVERAGE.md`,
"Protezione osd/motion 2026-11-27"):

- dopo il SET si rilegge il blob intero e si confrontano tutti i byte fuori dai campi modificati
  (vista ABI sull'SDK, filo GET1002 sul nativo con la tabella `PICTURE_WIRE` dei campi e la
  griglia a 12 byte per riga): un solo byte diverso da' `verified=false` con avviso, che nomina
  `byRelRecordChan[0]` quando e' quello ("la camera ha disattivato la registrazione su movimento:
  riattivala dall'app EZVIZ");
- sui modelli di `RELREC_CLEARED_BY_SET1003` (oggi solo CS-C6N-R200-1Q5WFL, da `row['model']`)
  con il flag acceso il salvataggio si ferma prima di inviare con
  `code: 'relrec_loss_confirmation_required'`; il pannello rimanda la richiesta con
  `confirm_relrec_loss: true` solo dopo "Salva comunque".

Nessun SET in piu' e nessun ripristino automatico in nessuno dei due casi.

Prova del 2026-11-28 sulla stessa C6N (autorizzata dal proprietario, un SET1003 SDK e il suo
ritorno): non esiste una via locale nota per riaccendere il flag.

- Sulla camera colpita `byEnableHandleMotion` (ABI 6913) era a 0 gia' prima del 27/11, mentre la
  gemella CS-C6N-R200-1Q5WFL con il flag intatto lo ha a 1. Un SET1003 con 6913=1 e
  `byRelRecordChan[0]`=1, e tutti gli altri 7750 byte invariati, e' stato accettato: la camera ha
  tenuto 6913=1 ma ha rimesso 7240 a 0. Quindi l'azzeramento non dipende da 6913, e il modello
  resta in `RELREC_CLEARED_BY_SET1003`. Subito dopo il blob di partenza e' stato riscritto e
  riletto identico.
- L'ISAPI incapsulato nell'SDK (`NET_DVR_STDXMLConfig`) non e' una via: `Event/triggers`,
  `motionDetection`, `record/tracks` e simili danno errore SDK 23 su queste C6N. Risponde solo
  `/ISAPI/EZVIZ/IPC/System/servicesSwitch`. GET1242 da' errore 17.
- Il piano di registrazione (GET1004) e' identico byte per byte sulle C6N con e senza il flag.

Il flag si riaccende solo dall'app EZVIZ.

## Aggancio proposto (testo originale; applicato il 2026-11-27, vedi sopra)

`camera_native_settings.py`, in `Settings.write_blob`, prima del percorso generico:

```diff
     def write_blob(self,group,channel,current,after):
+        if group in ('osd','motion'):
+            import camera_native_piccfg_set as picture
+            original=self.blobs.get((group,channel))
+            if original is None or current.get('key')!=group or current.get('revision')!=hashlib.sha256(original).hexdigest():
+                raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
+            # Il blob è condiviso: dopo un SET nessuna delle due revisioni è più valida.
+            for key in ('osd','motion'):self.blobs.pop((key,channel),None)
+            try:picture.apply(self.device,channel,group,original,current['revision'],current['_raw'],bytes(after),_allow_write=True)
+            except picture.PictureWriteError as error:raise RecordingError(str(error)) from None
+            return
         # A failed write can already have reached the camera: never retry it.
```

`camera_control.py` non richiede modifiche al salvataggio: `save_group` chiama già
`lib.write_blob(...)` nel percorso nativo e poi rilegge. Per passare osd/motion
dall'SDK al nativo in produzione basta aggiungerli a `camera_control.NATIVE_DEFAULT_GROUPS`
(oggi il nativo li raggiunge solo con l'argomento privato `_native_settings=True`); la decisione
del 2026-11-27 li lascia sull'SDK finche' non c'e' la protezione per la C6N.

## Cosa resta non verificato

- Nessuna scrittura fisica eseguita: effetto su camera, persistenza e normalizzazioni reali.
- Regioni derivate dall'inverso del GET (non misurate sul SET dell'SDK): orari della perdita
  video oltre il primo intervallo, maschera e uscite del movimento, orari del movimento oltre
  il primo intervallo, mascheramento (tamper), rettangoli privacy 2-4, coordinate nome/data
  dentro 0..704 × 0..576 (misurati solo 0/0, 291/564 per il nome e 837/1110→704/576 per la data).
- Equivalenza dell'intestazione autenticata e della sessione con quelle dell'SDK.
- Canali diversi da 1 e 2, altri firmware, codici di errore diversi da quelli misurati.
- Integrità di input/canary dell'SDK: resta UNKNOWN; non influisce sul percorso nativo, che
  non modifica i buffer ricevuti.

## Prova fisica proposta (la esegue il proprietario)

Su una camera per modello (C6N, H8c, C90 obiettivo 1 e 2), da console Python sul server,
mai via HTTP, una camera alla volta:

1. Lettura iniziale: GET SDK e GET nativo; conservare in RAM i 1968 byte e la vista SDK.
2. Per ogni campo del pannello (nome, mostra nome, coordinate nome/data ai limiti 0 e
   704/576 e a un valore intermedio, mostra data, formato, settimana, aspetto; abilitazione,
   sensibilità, evidenziazione, una zona della griglia, orari con più intervalli in giorni
   diversi): una chiamata `apply(..., _allow_write=True)` con una sola modifica.
3. Dopo ogni chiamata: GET SDK dell'intera struttura 7752 e confronto con la vista nativa
   riletta; tutti i campi non toccati (compresi perdita video, tamper, privacy) devono restare
   uguali. Controllo visivo dell'OSD su uno snapshot.
4. Ripristino dei valori iniziali con una nuova `apply` e verifica che il GET torni identico
   ai byte iniziali; in alternativa ripristino con l'SDK.
5. Una prova su una camera con tamper/privacy configurati, per coprire le regioni derivate.
6. Registrare in `docs/native-piccfg-set-audit.json` solo esiti e conteggi, mai valori,
   nomi o byte riletti.
