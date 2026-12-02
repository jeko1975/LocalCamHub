# Registrazione sulla microSD (RECORDCFG_V30): scrittura nativa

Gruppo `recording` di `camera_control.GROUPS`: GET 1004 / SET 1005, struttura di 508 byte.
Sul filo: GET `0x110020`, SET `0x110021`.

Stato: lettura nativa verificata su C6N e H8c (vedi `native-recordcfg-field-audit.json`).
La scrittura nativa c'e' ma **non e' stata confrontata con l'SDK originale**: per il SET1005
non esiste ancora nessuna fixture catturata. Dettagli in `docs/native-recordcfg-set-audit.json`.

## Funzione da chiamare

```python
import camera_native_recordcfg_set as recording

outcome = recording.apply(device, channel, original, revision, changes, _allow_write=True)
```

- `device`: `camera_native.Session` gia' autenticata (servono `command()` e `wire()`, che
  restituisce un `camera_native.Wire`).
- `channel`: int 1..64 (`first + lens - 1`, come in `camera_control.run`).
- `original`: i 508 byte di filo dell'ultima GET1004 (`Settings.blobs[('recording', channel)]`).
- `revision`: sha256 esadecimale di `original` (`Settings.revision('recording', channel)`).
- `changes`: dict con le chiavi di `camera_control.schema('recording')`: `enabled`, `audio`,
  `stream`, `post`, `pre`, `all_day_0..6`, `type_0..6`, `schedule` (7x8 stringhe
  `HH:MM-HH:MM/tipo`, validate come `camera_control.encode`).
- `_allow_write`: deve essere esattamente `True`. Qualsiasi altro valore solleva
  `PhysicalWriteBlocked` prima di guardare gli argomenti.

Per il percorso di `camera_control.save_group`, che passa le viste (`current['_raw']` e `after`),
c'e' l'adattatore `recording.changes_from_view(original, current['_raw'], after)`. Restituisce
solo i campi cambiati e rifiuta le differenze fuori dai campi esposti.

Esito: un dict `outcome` (`verified`, `changed_keys`, `ack`, `revision_after`, `_wire` con i
byte riletti). In caso di errore viene sollevata una sottoclasse di `RecordWriteError`
(che e' una `sd_recordings.RecordingError`) con `.outcome`:

| Eccezione | Significato |
|---|---|
| `ChangeError` (ValueError) | modifica non valida, nessun I/O |
| `WriteNotSent` | GET preliminare o connessione falliti: niente inviato |
| `RevisionChanged` | la GET fresca differisce dalla revisione: niente inviato |
| `WriteRejected` | ACK negativo completo (status0/status2): non si ritenta |
| `WriteUncertain` | ACK non misurato, EOF, troncato, timeout, oppure rilettura fallita dopo un ACK positivo: "rileggere prima di riprovare" |
| `WriteNotVerified` | ACK positivo ma rilettura diversa; `outcome['restore']` riporta l'unico ripristino |

## Garanzie

1. Una GET fresca deve essere identica byte per byte a `original`, altrimenti non si invia niente.
2. Il payload si ottiene da `original` cambiando solo i campi richiesti. Byte riservati e codici
   non toccati restano quelli letti, compreso l'alias di filo 9. Per tutti i campi dello schema
   il payload coincide con `camera_native_settings.update` (c'e' un test).
3. Il SET parte una sola volta e non viene mai ritentato.
4. Come confermato valgono solo le due forme di ACK positive misurate sugli altri SET.
5. La rilettura confronta tutti i campi decodificati da `camera_native_recordcfg_v30.decode`
   (semantica: 6 e 9 risultano uguali).
6. Se la rilettura non torna c'e' un solo ripristino dei byte originali, seguito da una rilettura
   di controllo. Se la camera e' rimasta invariata non si ripristina niente.
7. Non carica mai la DLL e nessuna rotta HTTP o richiesta del worker importa il modulo (c'e' un test).

## Aggiornamento 2026-11-27: aggancio applicato

`_write_recording` usa `changes_from_view` e poi `recording.apply`, senza l'insieme `native_writes`: il cancello e' `camera_control.settings_path` (default nativo dal 2026-11-27). Alias di filo 9: `camera_control.encode` accetta un tipo fuori da 0,1,2,3,4,6,13 solo dove la fascia lo contiene gia' (stessa regola di `apply`): il 9 resta modificabile e conservato, mai introdotto (`test_camera_control`, `test_native_settings`).

Comune a tutti i gruppi: `camera_native_settings.Settings.write_blob` instrada ogni gruppo alla
sua apply protetta (`WRITERS`); il vecchio percorso generico che rimandava il blob GET con i soli
campi cambiati non esiste piu'. `Settings` nasce solo dalle sessioni native e `write_blob` lo
chiama solo `camera_control.save_group`, quindi le apply si raggiungono solo da
`camera_control.run`. Dal 2026-11-27 ("Nativo predefinito" in `docs/SDK_COVERAGE.md`) la via
si sceglie per gruppo con la costante `camera_control.NATIVE_DEFAULT_GROUPS` (image sul primo
obiettivo, encoding, speaker, recording); osd e motion restano sull'SDK. Per `recording` il default e'
nativo; sulla C90 la GET1004 non risponde e la lettura nativa da' "non disponibile", come
l'SDK, senza chiederlo all'SDK.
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

## Aggancio proposto (testo originale; applicato il 2026-11-27, vedi sopra)

`camera_native_settings.Settings.write_blob`:

```diff
-    def write_blob(self,group,channel,current,after):
+    def write_blob(self,group,channel,current,after):
+        if group=='recording' and 'recording' in self.native_writes:
+            import camera_native_recordcfg_set as recording
+            group_channel(group,channel);original=self.blobs.get((group,channel))
+            if original is None or current.get('key')!=group or current.get('revision')!=hashlib.sha256(original).hexdigest():
+                raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
+            changes=recording.changes_from_view(original,current['_raw'],after)
+            self.blobs.pop((group,channel),None)
+            recording.apply(self.device,channel,original,current['revision'],changes,_allow_write=True)
+            return
         # A failed write can already have reached the camera: never retry it.
```

Inoltre `Settings.__init__(self,device,native_writes=frozenset())` e
`session(row,*,_native_writes=frozenset())`, che passa il valore a `Settings`. In
`camera_control.run` l'insieme deve arrivare da una costante di codice, mai da `request`.
Dopo `write_blob`, `save_group` rilegge comunque e calcola `verified`: va bene, e' una
GET in piu' di sola lettura.

Da sistemare nell'integrazione: nel percorso nativo `existing.view` lascia l'alias di filo 9
e la UI mostra `/9`. Pero' la regex di `camera_control.encode` accetta solo `0|1|2|3|4|6|13`,
quindi una camera che riporta 9 in qualunque fascia non si lascia modificare il calendario.
Le correzioni possibili sono due: accettare 9 nella regex (come fa `apply`, solo dove e' gia'
presente) oppure mostrare 9 come 6 nella vista nativa.

## Cosa resta da verificare fisicamente

- Forma del SET1005 rispetto all'SDK originale: azzeramento dei riservati, alias 6/9, header
  autenticato e dimensioni/capacita' accettate. Si fa con `tools/recordcfg_sdk_capture.py`.
- ACK reali del SET1005 (positivo, rifiuto, eventuale payload) e comportamento sui timeout.
- Valori che la camera normalizza o ignora, e l'effetto reale sulla registrazione.
- C90: la GET1004 non risponde (SDK23 / nativo status13), quindi `apply` non parte.
- Secondo obiettivo (H8c/C90 multi-lente) e firmware diversi.

## Procedura di prova fisica proposta (la esegue il proprietario)

1. Sulla macchina con l'SDK: `python tools/recordcfg_sdk_capture.py capture --sdk-dir <cartella SDK>`.
   L'SDK fa login solo su 127.0.0.1, su un peer dello script. Lo script scrive
   `test_recordcfg_sdk_contract_fixtures.json`, poi si lancia
   `python tools/recordcfg_sdk_capture.py compare`. Se ci sono differenze, adeguare
   `encode_payload` e il contratto, poi aggiornare l'audit (`SDK_compared`).
   La suite esegue da sola `CapturedSDKFixtureTests`.
2. Su una sola camera di prova (C6N), lente 1, fuori dagli orari critici: leggere e salvare
   a parte i byte originali (solo in RAM o in un file locale non versionato).
3. Una sola chiamata `apply` con una modifica reversibile e innocua, per esempio
   `{'pre': <valore diverso>}`. Controllare `outcome['verified']` e `reread_identical_to_sent`.
4. Una seconda `apply` che rimette il valore originale, poi verificare con l'SDK
   (`NET_DVR_GetDVRConfig` 1004) che i 508 byte normalizzati coincidano con quelli di partenza.
5. Ripetere con `schedule` (una sola fascia) e con `enabled`, controllando dall'app o dalla SD
   che la registrazione si comporti come atteso.
6. Ripetere su H8c (lente 1 e, se esposta, lente 2). Per la C90 solo la GET di controllo.
7. Registrare l'esito nell'audit senza salvare valori o byte della camera. Solo dopo, abilitare
   `native_writes={'recording'}` nell'integrazione.
