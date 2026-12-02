# Gruppo `speaker`: scrittura nativa protetta (volume altoparlante e ingresso audio)

Stato al 2026-11-27: **volume nativo predefinito** (`camera_control.NATIVE_DEFAULT_GROUPS`,
vedi "Nativo predefinito" in `docs/SDK_COVERAGE.md`). L'ingresso audio resta non esposto da
`camera_control`. Nessuna rotta HTTP o richiesta del worker cambia la via.

## Funzioni da chiamare

| Comando | Funzione | Modifiche ammesse |
| --- | --- | --- |
| Volume altoparlante GET3237/SET3238 (wire `0x113026`/`0x113027`, 68 byte) | `camera_native_audioout_volume_set.apply` | `{'volume': 0..100}` |
| Ingresso audio GET3201/SET3202 (wire `0x113201`/`0x113202`, 8 byte) | `camera_native_audio_input_set.apply` | `{'input_type': 0\|1, 'volume': 0..100, 'noise_filter': 0\|1}` (anche solo alcune chiavi) |

Firma (identica per i due moduli):

```python
apply(device, channel, wire, revision, changes, *, ack_timeout=8.0, _allow_write=True) -> dict
```

- `device`: `camera_native.Session` già autenticata (serve `command()`, `wire()`;
  se presenti, `first`/`count` limitano il canale agli obiettivi della telecamera).
- `channel`: 1..64 e dentro `first..first+count-1`.
- `wire`: i byte **esatti** della GET letta (per il volume è `Settings.blobs[('speaker', channel)]`).
- `revision`: `sha256(wire).hexdigest()`, la stessa di `Settings.revision`.
- `read_revision(device, channel)` nei due moduli restituisce `{'wire', 'revision', 'values'}`
  per chi non ha la cache di `Settings` (l'ingresso audio non è nei gruppi di `Settings`).

Esiti:

- ritorno normale: `outcome['verified'] is True`, `new_revision` = revisione dei byte riletti;
  `reason == 'no_change'` se non c'era nulla da cambiare (nessun traffico);
- `PhysicalWriteBlocked`: manca `_allow_write=True` (controllo d'identità: `1` o `'True'`
  non bastano); nessun argomento viene ispezionato;
- `WriteRefused` (`sent=False`): niente inviato (revisione cambiata, valori o profilo non
  misurati, canale fuori dagli obiettivi, collegamento non aperto);
- `WriteUncertain` (`sent=True`): SET inviata, esito sconosciuto. Messaggio "rileggere i
  valori prima di riprovare"; `outcome['ack']` descrive la risposta ricevuta;
- `WriteNotVerified` (`sent=True`): ACK positivo ma rilettura diversa; `outcome['restore']`
  riporta l'unico tentativo di ripristino (`fields_restored`, `exact_bytes_restored`).

## Garanzie (verificate solo con il dispositivo finto su loopback)

1. Prima di inviare: GET di controllo su una connessione propria; se i byte differiscono da
   `wire` la scrittura è rifiutata.
2. SET costruita con il serializzatore misurato (`encode_request`): corpo, lunghezza,
   famiglia, comando e canale nell'intestazione coincidono byte per byte con le fixture
   dell'SDK originale (`test_audioout_sdk_contract_fixtures.json`,
   `test_audioinput_sdk_contract_fixtures.json`). I byte 8:12 (parola di autenticazione)
   e 16:24 dipendono dalla sessione; i byte 24:30 restano zero come in tutte le GET native.
3. Una sola SET, mai ritentata: nessun ciclo, nessun rinvio dopo errori o timeout.
4. Risposta accettata solo nelle forme di ACK misurate (volume: status/returned/payload
   `(1,0,0)` e `(1,99,1)`; ingresso audio: `(1,0,0)`, `(1,0,1)`, `(1,0,8)`, `(1,3,8)`,
   `(1,99,0)`); qualsiasi altra forma, chiusura, troncamento o timeout = esito incerto.
   Anche gli ACK negativi misurati (SDK 9 e 2) sono esito incerto: SDK 9 non distingue un
   rifiuto da una ricezione incompleta.
5. Dopo l'ACK positivo: rilettura; confronto dei campi richiesti, della parola di
   dimensione e dei byte riservati.
6. Se la rilettura non torna: un solo tentativo di ripristino dei valori originali (una SET,
   una GET), riportato nell'esito. Se la rilettura dopo l'ACK fallisce, nessun ripristino
   (lo stato è ignoto): `WriteUncertain`.
7. Nessun import di `camera_control`/`sd_recordings`, nessun caricamento di librerie
   (test in sottoprocesso).

Politiche prudenziali: byte riservati della GET non nulli (volume 5:68, ingresso audio
3:8) = profilo non misurato, scrittura rifiutata prima dell'invio, perché il serializzatore
SDK li azzera e il ripristino esatto sarebbe impossibile. Codici non documentati restano
invariati se non toccati; valori nuovi solo documentati (il volume 255 trasmesso dall'SDK
in prova sintetica non è ammesso come nuovo valore).

## Aggiornamento 2026-11-27: aggancio applicato

`_write_speaker`: solo il volume (byte 4); qualsiasi altra differenza della vista e' rifiutata. Un GET con riservati non nulli e' rifiutato prima dell'invio (prima la build di prova li conservava). L'ingresso audio resta non esposto da `camera_control`.

Comune a tutti i gruppi: `camera_native_settings.Settings.write_blob` instrada ogni gruppo alla
sua apply protetta (`WRITERS`); il vecchio percorso generico che rimandava il blob GET con i soli
campi cambiati non esiste piu'. `Settings` nasce solo dalle sessioni native e `write_blob` lo
chiama solo `camera_control.save_group`, quindi le apply si raggiungono solo da
`camera_control.run`. Dal 2026-11-27 ("Nativo predefinito" in `docs/SDK_COVERAGE.md`) la via
si sceglie per gruppo con la costante `camera_control.NATIVE_DEFAULT_GROUPS` (image sul primo
obiettivo, encoding, speaker, recording); osd e motion restano sull'SDK. Per `speaker` (volume) il
default e' nativo; l'ingresso audio resta non esposto.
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

`camera_native_settings.py`, solo per il volume (già nei gruppi):

```diff
     def write_blob(self,group,channel,current,after):
+        if group=='speaker':return self._write_speaker(channel,current,after)
         # A failed write can already have reached the camera: never retry it.
         command,body=self.payload(group,channel,current,after)
@@
+    def _write_speaker(self,channel,current,after):
+        import camera_native_audioout_volume_set as speaker
+        group_channel('speaker',channel)
+        original=self.blobs.get(('speaker',channel))
+        if original is None or current.get('key')!='speaker' or current.get('revision')!=speaker.revision(original) or current.get('_raw')!=view('speaker',original):
+            raise RecordingError('Impostazioni da rileggere prima del salvataggio.')
+        raw=current['_raw']
+        if not isinstance(after,(bytes,bytearray)) or len(after)!=68 or after[:4]!=raw[:4] or after[5:]!=raw[5:]:
+            raise RecordingError('Modifica non supportata: nessuna modifica eseguita.')
+        # Once a SET is attempted, only a fresh GET can establish a new revision.
+        self.blobs.pop(('speaker',channel),None)
+        try:speaker.apply(self.device,channel,original,current['revision'],{'volume':after[4]},_allow_write=True)
+        except (speaker.WriteRefused,speaker.WriteUncertain,speaker.WriteNotVerified) as error:
+            raise RecordingError(str(error)) from None
```

`camera_control.save_group` non cambia: dopo `write_blob` rilegge e confronta già i campi.
Dal 2026-11-27 `speaker` usa la sessione nativa per default (`NATIVE_DEFAULT_GROUPS`), dopo
la prova fisica su C6N, H8c e C90 con la forma attuale della richiesta.

Ingresso audio (oggi non esposto da `camera_control`): servirebbero
`GROUPS['microphone']=(3201,3202,8,'Ingresso audio')` in `camera_control.py` con i campi
`add('input_type',...,0,options={0:'Microfono',1:'Linea'})`, `add('volume',...,1)`,
`add('noise_filter',...,2,options=yes)`, l'esclusione di `ability()` come per `speaker`;
in `camera_native_settings.py` `GROUPS['microphone']=(0x113201,0x113202,8,True)`, una
`view()` dedicata (la struttura non ha `dwSize`: restituire
`camera_native_audioinput.sdk_view(data)` senza scrivere la lunghezza nei primi 4 byte) e
un `_write_microphone` analogo che chiami
`camera_native_audio_input_set.apply(..., {'input_type':after[0],'volume':after[1],'noise_filter':after[2]}, _allow_write=True)`.

## Evidenza fisica esistente (cosa era stato provato davvero)

`SDK_COVERAGE.md` riporta che la build di prova nativa, prima del blocco del 2026-10-23,
ha cambiato, riletto e ripristinato esattamente i byte del volume su un esemplare C6N,
H8c e C90. Quella build usava la forma `Settings.write_blob`: blob della GET con il solo
byte 4 cambiato (byte 2:4 e riservati conservati), intestazione con byte 24:32 a zero
(niente canale in 30:32), ACK accettato con seconda parola e stato a 1, primo canale.
La funzione nuova invia invece la forma dell'SDK: byte 2:4 e 5:68 a zero (le GET reali
avevano i 63 riservati a zero), canale nell'intestazione 30:32, ACK accettato solo nelle
forme misurate. Per l'ingresso audio esistono solo confronti di GET3201, nessuna scrittura.

## Non verificato senza telecamera

- byte esatti di questa SET3238 e forma dell'ACK reale (canale in 30:32, byte 2:4 a zero);
- qualunque SET3202 reale, il suo ACK e i byte riservati grezzi 3:8 della GET3201;
- secondo obiettivo esplicito (C90 canale 2) per entrambi i comandi;
- persistenza dopo riavvio, effetto acustico, cattura microfono;
- scritture concorrenti tra GET di controllo e SET (finestra non eliminabile dal protocollo);
- contratto SDK completo, altri firmware e altre famiglie.

## Prova fisica proposta (la esegue il proprietario)

Su un PC di prova, non sul server di produzione, con una telecamera per famiglia
(C6N, H8c, C90) e il sorgente del repository; volume basso per evitare suoni forti.

```python
import time, camera_native as native
import camera_native_audioout_volume_set as speaker
import camera_native_audio_input_set as mic
row = {'host': '<ip>', 'username': '<utente>', 'password': '<password>'}
with native.Session(row, deadline=time.monotonic()+120) as device:
    a = speaker.read_revision(device, device.first)
    target = 10 if a['values']['volume'] != 10 else 20
    r1 = speaker.apply(device, device.first, a['wire'], a['revision'], {'volume': target}, _allow_write=True)
    b = speaker.read_revision(device, device.first)
    r2 = speaker.apply(device, device.first, b['wire'], b['revision'], a['values'], _allow_write=True)
    c = speaker.read_revision(device, device.first)
    print(r1['ack'], r1['comparison'], r2['ack'], c['wire'] == a['wire'])
```

1. Volume, primo canale: annotare `ack` (forma), `comparison.opaque_header_unchanged` e se
   `c['wire'] == a['wire']` (ripristino esatto). Facoltativo: GET con l'SDK prima e dopo
   per confrontare la vista normalizzata.
2. C90: ripetere con `device.first + 1` (secondo obiettivo).
3. Ingresso audio: stessa sequenza con `mic`, cambiando solo `noise_filter` o `volume` e
   ripristinando `a['values']`. Un `WriteRefused` per byte riservati non nulli è già un
   risultato da annotare (nulla è stato inviato).
4. Revisione cambiata: tra `read_revision` e `apply` cambiare il volume dall'app EZVIZ;
   atteso `WriteRefused` e nessuna SET.
5. Mai ripetere a mano dopo `WriteUncertain`: prima `read_revision`, poi decidere.
6. Riportare in `docs/native-speaker-set-audit.json` solo forme e flag, mai credenziali,
   indirizzi o byte grezzi.
