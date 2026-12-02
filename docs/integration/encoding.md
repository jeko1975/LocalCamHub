<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Gruppo `encoding` (Qualità video e audio): integrazione nativa

Comandi: GET 1040 / wire `0x110040`, SET 1041 / wire `0x110041`, struttura 116 byte.
Moduli: `camera_native_compresscfg_v30.py` (lettura e vista SDK),
`camera_native_compresscfg_set.py` (encoder misurato e `apply`),
`camera_native_compresscfg_contract.py` (forme di ACK misurate).
Audit: `docs/native-compresscfg-set-audit.json`, `docs/native-compresscfg-field-audit.json`.

Stato: lettura nativa verificata sulle camere (C6N/H8c/C90, primo canale).
Scrittura nativa completa e verificata **solo offline** (peer finto su TCP loopback,
fixture SDK). Nessuna scrittura fisica è stata eseguita: la produzione usa ancora l'SDK.

## Funzione da chiamare

```python
import camera_native_compresscfg_set as compresscfg
result = compresscfg.apply(device, channel, original_wire, changes,
                           revision=sha256_hex_of_original_wire,
                           caps=None, ack_timeout=8.0, _allow_write=True)
```

- `device`: `camera_native.Session` già autenticata (quella di `camera_native_settings.session`).
- `channel`: 1..64 (`first + lens - 1`).
- `original_wire`: i 116 byte della risposta GET 1040 letti dal chiamante (la revisione).
- `revision`: sha256 esadecimale di `original_wire` (quello che `Settings.revision` restituisce).
- `changes`: **o** la struttura ABI SDK modificata (116 byte, derivata da
  `camera_native_compresscfg_v30.sdk_view(original_wire)`, cioè esattamente il
  `raw` che `camera_control.save_group` costruisce), **o** un dict con le chiavi
  di `camera_control.schema('encoding', ...)` (`main_*`/`sub_*`: `resolution`,
  `codec`, `efficiency`, `fps`, `bitrate`, `rate_mode`, `quality`, `audio`,
  `audio_codec`, `keyframe`) insieme a `caps` = albero `AudioVideoCompressInfo`
  (solo input: opzioni, limiti e vincoli risoluzione→fps/bitrate).
- `_allow_write`: deve essere esattamente `True` (controllo di identità). Qualsiasi altro
  valore, o la sua assenza, solleva `PhysicalWriteBlocked` senza toccare gli argomenti.
  È un argomento Python privato: nessuna rotta HTTP né richiesta del worker lo può fornire.

Esito positivo: dict con `verified=True`, `changed_fields`, `unexpected_changes`
(campi cambiati dalla camera senza richiesta, solo informativo), `revision_after`,
`wire_after` (nuovo blob da tenere come revisione), `sdk_view_after`, `set`, `restore=None`.
Se non c'è nessuna modifica: `sent=False`, nessuna connessione.

Errori (tutti sottoclassi di `sd_recordings.RecordingError`, con `exc.outcome`):

| Eccezione | Quando | Inviato? |
| --- | --- | --- |
| `InputPolicyError` (ValueError) | canale, dimensioni, campi riservati, codici non misurati, vincoli capability | no, nessuna connessione |
| `ObservedInputSizeRejected` | dwSize dichiarato 115 (equivalente SDK17) | no |
| `RevisionChanged` | sha256 diverso o GET di controllo con byte diversi | no |
| `CompressionWriteError` | GET di controllo fallita o connessione SET non aperta | no |
| `WriteRejected` | ACK misurato negativo: status0 (SDK9) o status2 (SDK2) | sì, una volta |
| `WriteUncertain` | EOF, ACK troncato, timeout, reset, ACK non misurato, rilettura fallita | sì, una volta; "rileggere prima di riprovare" |
| `WriteNotVerified` | rilettura diversa, ripristino riuscito (`restored_exact` o `restored_sdk_equivalent`) | sì, due SET |
| `RestoreFailed` | rilettura diversa e ripristino rifiutato/incerto/diverso/non riletto | sì, al massimo due SET |

## Garanzie (dimostrate dai test offline)

1. Revisione: sha256 e GET di controllo devono coincidere byte per byte con `original_wire`.
2. Payload: `encode_request` (encoder misurato) produce la coda identica alle fixture SDK;
   attraverso `apply` i cinque profili positivi capacity116 che fanno andata e ritorno
   (baseline, zero, selectors, event_enabled, event_auto; canali 1, 2, 64) escono identici byte per byte.
3. Un solo invio, mai ritentato; il ripristino è al massimo uno.
4. ACK accettati solo nelle forme misurate (status1/returned0 senza payload; status1/returned99/`7F`).
5. Rilettura GET e confronto delle estensioni dei campi modificati (e dei valori schema se `changes` è un dict).
6. Ripristino: SET della struttura SDK originale (stessa codifica misurata), poi GET.
   `restored_exact` se il wire riletto è identico, `restored_sdk_equivalent` se la vista SDK è identica
   (ad esempio GET wire 0 nel flusso principale torna come 3, come fa l'SDK).
7. Prima di inviare verifica che anche il ripristino sia codificabile: se no, non scrive.
8. Nessun caricamento di HCNetSDK.dll; i test lo negano insieme alle connessioni non loopback.

Campi scrivibili: i 19 campi nominati dei record 0 (registrazione normale, `main_*`),
2 (registrazione evento) e 3 (trasmissione di rete, `sub_*`). Il record 1 riservato, il byte 15
di ogni record e la dimensione non si modificano (rifiuto locale). Il byte del tipo di flusso del
record riservato segue comunque la mappatura SDK (vista SDK 1 → wire 3), come l'SDK originale.

## Aggiornamento 2026-11-27: aggancio applicato

`Settings.read_blob` restituisce per `encoding` la vista SDK di `camera_native_compresscfg_v30.sdk_view`; `_write_encoding` passa l'ABI SDK modificata da `save_group` a `compresscfg.apply`. `camera_native_settings.update`/`stream_wire` non sono piu' usati per scrivere.

Comune a tutti i gruppi: `camera_native_settings.Settings.write_blob` instrada ogni gruppo alla
sua apply protetta (`WRITERS`); il vecchio percorso generico che rimandava il blob GET con i soli
campi cambiati non esiste piu'. `Settings` nasce solo dalle sessioni native e `write_blob` lo
chiama solo `camera_control.save_group`, quindi le apply si raggiungono solo da
`camera_control.run`. Dal 2026-11-27 ("Nativo predefinito" in `docs/SDK_COVERAGE.md`) la via
si sceglie per gruppo con la costante `camera_control.NATIVE_DEFAULT_GROUPS` (image sul primo
obiettivo, encoding, speaker, recording); osd e motion restano sull'SDK. Per `encoding` il default e'
nativo su ogni obiettivo.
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

`camera_native_settings.py`: la vista del gruppo `encoding` deve diventare quella SDK, altrimenti
il byte del tipo di flusso e la WORD +26 non corrispondono all'ABI che l'encoder misurato si aspetta.

```diff
@@ def read_blob(self,group,channel):
         number,_,size,channel_tail=GROUPS[group];data=self.read(number,struct.pack('!I',channel) if channel_tail else b'')
         if not data:return None
-        result=view(group,data);self.blobs[(group,channel)]=bytes(data);return result
+        if group=='encoding':
+            import camera_native_compresscfg_v30 as compresscfg_v30
+            try:result=compresscfg_v30.sdk_view(data)
+            except compresscfg_v30.CompressionConfigError:raise RecordingError('Versione dei parametri non compatibile: nessuna modifica eseguita.') from None
+        else:result=view(group,data)
+        self.blobs[(group,channel)]=bytes(data);return result
@@ def write_blob(self,group,channel,current,after):
         # A failed write can already have reached the camera: never retry it.
+        if group=='encoding':
+            import camera_native_compresscfg_set as compresscfg
+            original=self.blobs.get((group,channel))
+            if original is None or current.get('key')!=group or current.get('revision')!=hashlib.sha256(original).hexdigest():
+                raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
+            # Once a SET is attempted, only a fresh GET can establish a new revision.
+            self.blobs.pop((group,channel),None)
+            result=compresscfg.apply(self.device,channel,original,bytes(after),revision=current['revision'],_allow_write=True)
+            if result.get('wire_after'):self.blobs[(group,channel)]=result['wire_after']
+            return
         command,body=self.payload(group,channel,current,after)
```

`camera_control.py`: nessuna modifica necessaria. `save_group` valida già campi e vincoli
capability, passa `bytes(raw)` (ABI SDK) a `lib.write_blob` e poi rilegge con `group_state`.
Dal 2026-11-27 `encoding` e' nativo per default (`NATIVE_DEFAULT_GROUPS`); la scelta SDK/nativo
resta una decisione Python, non un campo HTTP.

Nota su `camera_native_settings.update`/`stream_wire`: per `encoding` non vanno più usati dopo
l'aggancio (scrivevano il wire GET con patch locali, non la codifica SDK misurata).

Testo proposto per `docs/SDK_COVERAGE.md` (sezione Compression SET1041), da aggiungere
dall'integratore: "2026-11-26: `apply` privato con `_allow_write=True`: revisione, un solo SET
misurato, ACK misurati, rilettura e un solo ripristino; 16 test su peer TCP loopback senza SDK.
Nessuna scrittura fisica: la produzione resta sull'SDK."

## Non verificato (serve la camera)

- Nessuna scrittura fisica su nessun modello; effetti reali su bitrate/fps/codec/audio.
- Forme di ACK delle camere reali (quelle accettate vengono dal peer sintetico dell'SDK).
- Byte opachi 16..29 dell'intestazione SDK: si usa l'intestazione della sessione nativa
  (stessa forma delle GET verificate) con il canale in 30..31 come nella fixture.
- Latenza di applicazione: la rilettura è immediata come nel percorso SDK di `save_group`;
  se la camera applica in ritardo si avrebbe un falso disallineamento seguito da ripristino.
- Secondo obiettivo/canali > 1 sull'hardware (solo canali 1, 2, 64 su fixture).
- Valori intermedi dei campi: per ogni posizione sono misurati 0, 255 e un valore campione;
  la regola copia/inversione byte per i valori intermedi è inferita dalla struttura.
- Codici di tipo flusso non misurati: record riservato con vista 254. Se una camera reale lo riporta,
  `apply` rifiuta localmente: serve una misura SDK. Il record evento con vista SDK 1 (e 126) e' stato
  misurato il 2026-11-27 su una C90 reale (l'SDK serializza 1 come 3): vedi `docs/native-physical-check-2026-11-27.json`.
- Mappatura SDK10 (timeout): non osservata; un timeout è "esito incerto".

## Procedura di prova fisica proposta (la esegue il proprietario)

1. Offline, prima della camera: per ogni modello leggere GET 1040 nativo, calcolare
   `sdk_view` e passarla all'oracolo SDK su peer sintetico (come per le fixture) con una modifica
   scelta; confrontare la coda SET dell'SDK con `encode_request` (byte per byte). Nessun valore salvato.
2. Su una camera C6N, fuori orario, servizio fermo: una sola chiamata
   `apply(..., {'sub_keyframe': valore_attuale+1}, caps=caps, _allow_write=True)` sul canale 1.
   Annotare solo la classe d'esito, `set['completion']`, `reply_bytes` e `verified`.
3. Rileggere con l'SDK ufficiale (GetDVRConfig 1040) e confrontare con `sdk_view_after`.
4. Riportare il valore originale con un secondo `apply` (changes = `sdk_view(original_wire)`
   riletta) e verificare l'uguaglianza con la revisione iniziale.
5. Ripetere 2-4 per i campi `main_*`/`sub_*` uno alla volta (risoluzione e codec per ultimi,
   perché riavviano il flusso), poi su H8c e C90; sul C90 anche il canale del secondo obiettivo.
6. Fermarsi al primo `WriteUncertain`, `RestoreFailed` o ACK non misurato: rileggere e annotare
   la forma di risposta (senza dati di configurazione) per estendere il contratto.
7. Solo dopo esito positivo su tutti i modelli l'integratore applica l'aggancio sopra.
