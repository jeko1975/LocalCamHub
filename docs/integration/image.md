<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Gruppo `image`: integrazione della scrittura nativa SET1068

Stato al 2026-11-26: **lettura e scrittura native pronte nel codice e provate solo
su una telecamera finta su loopback**. Nessuna telecamera reale è stata contattata, la DLL
non è stata caricata e la produzione usa ancora l'SDK. Il passaggio al nativo richiede la
prova fisica descritta in fondo.

## Funzione da chiamare

```python
import camera_native_ccdparamcfg_set as ccd

outcome = ccd.apply(device, channel, blob, revision, changes, _allow_write=True)
```

| Argomento | Significato |
| --- | --- |
| `device` | `camera_native.Session` già autenticata (quella di `camera_native_settings.session`); serve `device.first` |
| `channel` | `lChannel` dell'SDK; accettato solo se uguale a `device.first` (1 o 64, i valori osservati) |
| `blob` | i 152 byte *wire* letti con GET1067 (`Settings.blobs[('image', channel)]`) |
| `revision` | sha256 esadecimale di `blob` (`Settings.revision('image', channel)`) |
| `changes` | `{offset ABI: int}` solo sui 74 campi documentati (byte, oppure DWORD little-endian agli offset 16, 32, 36, 88, 92, 96, 100, 136, 140). `dwSize` e i byte riservati sono rifiutati |
| `_allow_write` | deve essere esattamente `True`; con qualsiasi altro valore la funzione solleva `PhysicalWriteBlocked` prima di toccare gli argomenti |

Esiti:

- ritorno normale: `outcome['status'] == 'applied_verified'`, con `outcome['_blob']`
  (nuovi byte riletti) e `outcome['revision']`;
- `InputPolicyError` (`ValueError`): input locale non ammesso, niente traffico;
- `WriteRefused` (`RecordingError`): niente inviato (`not_sent_revision_changed`,
  `not_sent_check_unavailable`, `not_sent_connection_failed`);
- `WriteOutcomeError` (`RecordingError`): SET inviato o forse inviato; `.outcome['status']`
  vale `write_uncertain`, `write_rejected`, `readback_unavailable`,
  `readback_mismatch_restored` o `readback_mismatch_restore_failed`.

## Garanzie

1. Prima dell'invio un GET1067 nuovo deve coincidere byte per byte con `blob`; altrimenti niente SET.
2. Il SET è costruito da `encode_request`/`encode_payload`, che sulle 11 fixture con richiesta
   riproducono la coda di 152 byte dell'SDK originale; l'intestazione coincide con quella
   dell'SDK quando le passa gli stessi byte di sessione (test `test_requests_match_original_SDK_fixture_bytes`).
3. Un solo invio, mai ritentato, nemmeno dopo errori di rete o di invio.
4. Sono successo solo le due forme di ACK positive misurate (16 byte status1/returned0, con
   la seconda DWORD opaca; 17 byte status1/returned99/`7f`). status0 (SDK9) e status2 (SDK2)
   completi danno `write_rejected`. Tutto il resto è `write_uncertain`: ACK troncato con EOF,
   EOF vuoto (anche il caso storico no-ACK/hold2s/EOF, che **non** diventa successo), timeout,
   reset, dimensioni, stati, payload o byte in coda non misurati. Dopo un esito incerto o
   negativo non si rilegge, non si ripristina e non si riprova: il messaggio chiede di rileggere.
5. Dopo un ACK positivo si rilegge e si confrontano gli offset richiesti; le altre differenze
   sui campi documentati sono riportate in `other_field_changes`.
6. Se la rilettura non coincide: un solo SET di ripristino di `sdk_view(blob)`, poi rilettura;
   l'esito (`restore.verified`, `restore.wire_identical`) è riportato. Se la rilettura dopo
   l'ACK positivo non riesce, il ripristino non viene tentato (stato ignoto).
7. Nessuna rotta HTTP né il worker (`sd_recordings` chiama `camera_control.run(row, request)`)
   possono raggiungere la funzione: verificato dal test `test_no_HTTP_or_worker_module_reaches_the_write`.

## Aggiornamento 2026-11-27: aggancio applicato

`_write_image`: le modifiche sono `{offset ABI: valore}` dei campi cambiati, come nel diff proposto. Gli errori di politica di `ccd` e del lettore (`CCDParamError`) diventano `RecordingError`.

Comune a tutti i gruppi: `camera_native_settings.Settings.write_blob` instrada ogni gruppo alla
sua apply protetta (`WRITERS`); il vecchio percorso generico che rimandava il blob GET con i soli
campi cambiati non esiste piu'. `Settings` nasce solo dalle sessioni native e `write_blob` lo
chiama solo `camera_control.save_group`, quindi le apply si raggiungono solo da
`camera_control.run`. Dal 2026-11-27 ("Nativo predefinito" in `docs/SDK_COVERAGE.md`) la via
si sceglie per gruppo con la costante `camera_control.NATIVE_DEFAULT_GROUPS` (image sul primo
obiettivo, encoding, speaker, recording); osd e motion restano sull'SDK. Per `image` il default e'
nativo solo sull'obiettivo 1: GET1067 non ha selettore di canale, quindi dal secondo obiettivo
lettura e salvataggio restano sull'SDK.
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

In `camera_native_settings.Settings.write_blob`, all'inizio:

```diff
     def write_blob(self,group,channel,current,after):
+        if group=='image':
+            import camera_control as control
+            import camera_native_ccdparamcfg_set as ccd
+            original=self.blobs.get((group,channel))
+            if original is None or current.get('key')!=group or current.get('revision')!=hashlib.sha256(original).hexdigest():
+                raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
+            changes={f['_offset']:control.decode(after,f) for f in current['fields'] if control.decode(current['_raw'],f)!=control.decode(after,f)}
+            # Once a SET is attempted, only a fresh GET can establish a new revision.
+            self.blobs.pop((group,channel),None)
+            try:ccd.apply(self.device,channel,original,current['revision'],changes,_allow_write=True)
+            except ccd.InputPolicyError as error:raise RecordingError(str(error)) from None
+            return
         # A failed write can already have reached the camera: never retry it.
```

Funziona perché per `image` la vista UI di `view('image', ...)` ha gli stessi offset dell'ABI
SDK e i campi dello schema sono byte o la DWORD little-endian a 32. `camera_control.save_group`
non cambia. Dal 2026-11-27 `run` apre `settings_session` per `image` quando l'obiettivo e' il
primo (`camera_control.settings_path`), l'SDK negli altri casi. La rilettura di `save_group` dopo il salvataggio
resta e costa un GET in più.

Nota sul percorso generico esistente: `Settings.write_blob` controlla `family!=1`, cioè la
seconda DWORD dell'ACK, che le fixture SDK mostrano opaca (per esempio `0x12345678` nell'ACK
da 17 byte). Per `image` il percorso sopra lo scavalca; per gli altri gruppi va valutato da chi
li integra.

## Cosa resta non verificato

- Equivalenza dell'intestazione autenticata: l'SDK mette 6 byte (MAC locale) agli offset 24..29,
  il nativo zeri; non si sa se la telecamera li controlla.
- Forme di ACK reali delle telecamere (le fixture vengono da un peer sintetico) e comportamento
  della telecamera dopo ACK negativo o mancante.
- Effetti fisici (immagine, IR, luce, filtro giorno/notte), normalizzazioni del firmware
  (che farebbero scattare il ripristino), byte riservati fuori dai 10 azzerati.
- Secondo obiettivo e qualsiasi canale diverso da `device.first`: rifiutati, non verificati
  (GET1067 non porta un selettore di canale).
- Ripristino quando la telecamera rifiuta i valori originali.

## Prova fisica proposta (a cura del proprietario)

Senza DLL caricata, una telecamera per famiglia (C6N, H8c, C90), obiettivo 1, fuori orario.

1. Sessione con `camera_native_settings.session(row)`; `Settings.read_blob('image', first)`;
   annotare solo la revisione, non i valori.
2. `apply` con `{4: luminosità+1}` (o −1 se al massimo): atteso `applied_verified`; controllare
   a vista che l'immagine cambi appena.
3. `apply` dalla revisione nuova con `{4: valore originale}`: atteso `applied_verified` e GET
   finale uguale al blob iniziale tranne eventualmente i 10 byte riservati azzerati; annotarlo.
4. Revisione cambiata: leggere, modificare la luminosità dall'interfaccia web della telecamera,
   poi `apply` con la vecchia revisione: atteso `WriteRefused` / `not_sent_revision_changed`.
5. Normalizzazione: scegliere un campo con limiti noti (per esempio `exposure_us` a 32) e un
   valore fuori capacità ma nel tipo: annotare se l'esito è `readback_mismatch_restored`
   e se il ripristino torna identico.
6. C90: `apply` con channel 2 deve dare `InputPolicyError` senza traffico.
7. Registrare per ogni passo solo `status`, `ack.class`, `ack.origin`, `mismatched_offsets`,
   `restore.verified`/`wire_identical`; niente byte grezzi né credenziali.

Con i passi 2–6 superati sulle tre famiglie, `image` può passare dall'SDK al nativo.
