# Modelli del lettore targhe (plate_worker)

Confronto dei modelli della famiglia fast-alpr / open-image-models / fast-plate-ocr fatto
il 2026-11-26 su fotogrammi reali, e istruzioni per cambiare modello in produzione.
Questo documento riporta solo numeri aggregati: niente targhe, immagini o modelli
entrano nel repository.

## Banco di prova

- Telecamera `cam-ip-plate-a-1`: 26 clip, primi 60 s di ognuna. 13 clip sono quelle
  dell'ultima scansione microSD (12/11, 05:22-07:53 ora locale, quindi notte e alba);
  13 sono clip diurne di giorni diversi (10-15 ora locale).
  `cam-ip-plate-b-1` non ha video su `<nvr>\plate-b`: tutti i suoi file
  risultano rimossi nell'archivio, quindi è rimasta fuori.
- I video sono 3840x2160. Come fa il server (`scale=w=min(1920\,iw)`, mjpeg `-q:v 3`), i
  fotogrammi vengono portati a 1920x1080 e ricompressi in JPEG, poi letti a **1 fps**:
  1324 fotogrammi, 581 notturni e 743 diurni.
- Pipeline identica al worker: vista intera più 4 riquadri al 60% (modalità dettaglio
  `_historical_detail`), box duplicati unificati, massimo 32 ritagli; ONNX Runtime CPU,
  1 thread. I tempi sono tempo CPU del processo, misurati su un i9-14900K virtualizzato
  e con altri carichi in corso. Contano soprattutto i rapporti fra un modello e l'altro.
- Non esiste una verità manuale. Per l'OCR ho costruito una **pseudo-verità**: i box del
  detector t-640 riletti sul ritaglio alla risoluzione nativa 4K e tenuti solo quando
  almeno 2 OCR su 3 (cct_xs_v2, cct_s_v2, cct_s_v1) concordano su una targa nel formato
  `AA999AA`. Sono 1247 targhe: 604 di giorno, 643 di notte. I tre modelli votanti partono
  leggermente avvantaggiati; cct_xs_v1, che non vota, serve da riferimento.

## Causa principale degli scarti

Il worker manda come `confidence` il **minimo** fra confidenza OCR e confidenza del
detector, e il server scarta tutto ciò che sta sotto `confidence` (0.8). Sulle targhe
piccole di questi fotogrammi il detector resta fra 0.3 e 0.7: con t-384, solo l'1% delle
letture arriva a 0.8. Di notte nessuna lettura ci arriva, con nessun detector.
La confidenza OCR media invece è sopra 0.8 nel 90-99% dei casi, ma non distingue le
letture giuste da quelle sbagliate (vedi sotto).

Per questo il worker ora aggiunge a ogni lettura i campi opzionali `ocr_confidence`,
`detector_confidence`, `char_probs` e `alternatives` (vedi in fondo). `confidence` resta
il minimo di prima, così il server attuale si comporta esattamente come oggi.

## Detector

Modalità dettaglio (5 viste), soglia 0.45, OCR cct_xs_v2, 1324 fotogrammi.

| Detector | Fotogrammi con candidato | di cui notte (581) | Candidati | Conf. detector media | Letture con `confidence` ≥ 0.8 | ms CPU per vista | ms per fotogramma (5 viste) | Dimensione |
|---|---|---|---|---|---|---|---|---|
| yolo-v9-t-384 (attuale) | 420 | 231 | 707 | 0.665 | 1.0% | 28.5 | 142 | 7.8 MB |
| **yolo-v9-t-640** | **545** | 231 | 1259 | 0.697 | 10.1% | 70.8 | 354 | 7.8 MB |
| yolo-v9-s-608 | 552 | 238 | 1059 | 0.671 | 9.8% | 179.2 | 896 | 28.6 MB |

Con la sola vista intera (modalità legacy, live) la differenza è netta. A 0.45, t-384 trova
candidati in 11 fotogrammi su 1324, t-640 in 345, s-608 in 208. Questo perché, con
la vista intera a 384 px, una targa di circa 55 px sul fotogramma da 1920 si riduce a circa 11 px.
s-608 trova appena 7 fotogrammi in più di t-640 in modalità dettaglio, e meno di lui in
legacy, ma costa 2,5 volte la CPU e pesa 3,7 volte tanto: non conviene. t-512 non è stato
misurato fino in fondo: sta per costruzione fra t-384 e t-640.

## OCR

Ritagli dei box t-640 (5 viste, soglia 0.45) sul fotogramma da 1920 px; percentuali sulle
1247 targhe della pseudo-verità.

| OCR | Esatte a 1920 px | giorno | notte | Ogni posizione nelle prime 3 alternative | Esatte sul ritaglio 4K nativo | min(char_probs) ≥ 0.9: copertura / esatte | ms CPU per ritaglio | Dimensione |
|---|---|---|---|---|---|---|---|---|
| cct_xs_v2 (attuale) | 80.6% | 66.2% | 94.1% | 95.8% | 98.4% | 75.6% / 91.5% | 2.8 | 3.3 MB |
| cct_s_v2 | 91.3% | 82.5% | 99.5% | 99.0% | 99.1% | 81.6% / 98.0% | 18 | 5.3 MB |
| **cct_s_v1** | **93.2%** | **86.9%** | 99.1% | 99.0% | 95.9% | 81.3% / 99.7% | 33 | 7.6 MB |
| cct_xs_v1 (non votante) | 89.1% | 82.8% | 95.0% | 97.2% | 95.5% | 66.2% / 99.4% | 2.5 | 2.1 MB |

Sui candidati di t-640, senza pseudo-verità, la quota di letture nel formato `AA999AA` è
99.0% (xs_v2), 96.8% (s_v2), 89.1% (s_v1) e 88.8% (xs_v1). La stessa lettura su due
fotogrammi consecutivi (stesso box, 1 s di distanza), fra letture valide, si ripete nel
83.4% dei casi con xs_v2, 91.9% con s_v2, 92.2% con s_v1 e 91.1% con xs_v1.
Gli OCR mobile-vit (`european_mobile_vit_v2_ocr`, `global_mobile_vit_v2_ocr`) danno
letture nel formato solo nel 69-90% dei casi, con una coerenza fra fotogrammi più bassa,
e il modello europeo supera 0.8 di confidenza OCR solo nel 41-62% dei casi: scartati,
senza calcolarli sulla pseudo-verità.

Cosa dicono i numeri:
- cct_xs_v2 è "sicuro di sé" anche quando sbaglia: di giorno una targa su tre è sbagliata
  e la sua confidenza non lo segnala.
- La confidenza OCR media, calcolata sugli slot compresi quelli di riempimento, è ≥ 0.8
  in quasi tutte le letture. Come filtro non serve.
- Il minimo di `char_probs`, cioè il carattere più incerto, invece separa bene le letture
  giuste da quelle sbagliate: con cct_s_v1 o cct_s_v2 e soglia 0.9 si tengono circa 4
  letture su 5, giuste al 98-99.7%.
- Le prime 3 `alternatives` contengono il carattere giusto in ogni posizione nel 99% dei
  casi con i modelli S: correggere col formato è promettente.
- Il ritaglio nativo 4K porta cct_xs_v2 dall'80.6% al 98.4% e cct_s_v2 al 99.1%.
  Ridimensionare a 1920 px prima dell'analisi costa più di qualunque cambio di modello.

## Secondo passaggio OCR

Provato su ritaglio allargato (+10% in larghezza, +20% in altezza), con CLAHE e con i due
insieme. Nessuna variante migliora: la quota nel formato `AA999AA` va da -0.4 a -7
punti e la coerenza fra fotogrammi da 0 a -8 punti rispetto al ritaglio semplice. Il secondo passaggio quindi **non** è stato implementato.

## Licenze

| Componente | Licenza dichiarata | Note |
|---|---|---|
| fast-alpr, open-image-models, fast-plate-ocr (codice) | MIT | repository GitHub di ankandrew |
| detector `yolo-v9-*-license-plates-end2end.onnx` | nessuna licenza separata per i pesi | release `assets` di open-image-models; addestrati con YOLOv9 (GPL-3.0), compatibile con il progetto GPL-3.0-only |
| OCR `cct_*_global.onnx` + `*_plate_config.yaml` | nessuna licenza separata per i pesi | release `arg-plates` di fast-plate-ocr (repository MIT); dati di addestramento documentati solo in parte |

Dettagli in [THIRD_PARTY.md](../THIRD_PARTY.md). I pesi non vanno nel repository.

## Scelta finale (2026-11-27, pipeline con `image_hr`)

Le tabelle sopra misurano l'OCR sul ritaglio a 1920 px. Con la pipeline di produzione
finale (fotogramma nativo in `image_hr`, OCR sul ritaglio 4K, punteggio OCR e voto sulla
traccia lato server) la classifica degli OCR cambia: il misurato completo è in
[PLATE_EVAL.md](PLATE_EVAL.md). In sintesi, con il codice del worker e del server rigiocato
sulle inferenze registrate (70 clip, 3002 fotogrammi a 1 fps, decisione `auto`, carattere
più debole ≥ 0,9):

| Detector + OCR (ritaglio nativo) | Targhe salvate corrette | Spurie | ms CPU di inferenza per fotogramma |
|---|---|---|---|
| t-384 + cct_xs_v2 | 31 su 44 | 0 | 178 |
| t-384 + cct_s_v2 | 30 | 0 | 194 |
| **t-640 + cct_xs_v2** | **35** | **0** | 408 |
| t-640 + cct_s_v2 | 35 | 1 | 430 |
| t-640 + cct_s_v1 | 35 | 1 | 450 |

**Detector `yolo-v9-t-640-license-plates-end2end.onnx`** (soglia 0,45) e **OCR
`cct_xs_v2_global.onnx`**, cioè l'OCR già in produzione. Sul ritaglio nativo i modelli S
non leggono meglio di xs_v2 (letture esatte per box 94,7% xs_v2, 92,0% s_v2, 88,8% s_v1
contro la pseudo-verità) e producono qualche lettura spuria in più; costano 6-12 volte la
CPU per ritaglio. t-640 trova 4 targhe in più di t-384 (+13%) al costo di circa 230 ms
di CPU in più per fotogramma in modalità dettaglio: resta sotto il tempo reale alla
cadenza del server (1 fotogramma/s su un core). I tempi sono CPU del processo su questa
macchina (2 core virtuali, con altri carichi): contano i rapporti.

## Scelta del modello: `plate-models\worker.json`

Il server avvia il worker con il solo `--models`. Il worker legge, se c'è,
`plate-models\worker.json`; i parametri da riga di comando hanno la precedenza. Il file di
esempio è nel repository, [plate-models/worker.json.example](../plate-models/worker.json.example):

```json
{"detector": "yolo-v9-t-640-license-plates-end2end.onnx", "ocr": "cct_xs_v2_global.onnx", "detector_threshold": 0.45}
```

- Chiavi ammesse: `detector`, `ocr`, `ocr_config` e `detector_threshold`, con 0 < soglia < 1.
  Sono ammessi solo nomi di file, cercati in `detector\` e in `ocr\`. Una chiave
  sconosciuta o un percorso fanno fallire l'avvio del worker.
- `ocr_config` si può omettere: il worker cerca `<nome>_plate_config.yaml`, poi `<nome>_config.yaml`.
- Senza `worker.json` restano i modelli di sempre: t-384, cct_xs_v2 e soglia 0.45.
- La riga `ready` riporta i modelli effettivi in `engine` e le capacità `alternatives` e
  `image_hr`. Il server usa `image_hr` per scegliere la pipeline e mette `engine`,
  `worker.json`, l'impronta dei file dei modelli e la pipeline nell'hash dei parametri
  (`AnalysisSpec.engine`).

## Aggiornare la produzione (da fare a mano, non eseguito)

1. Modello nuovo: solo il detector. `yolo-v9-t-640-license-plates-end2end.onnx` è già in
   `<work>\_plate_eval\models\detector\` (sha256
   `c3c1026ca7d0585dd88084d68182dd897113712fa734ae1557ca70174440c076`); in alternativa
   `gh release download assets -R ankandrew/open-image-models -p yolo-v9-t-640-license-plates-end2end.onnx`.
   L'OCR `cct_xs_v2_global.onnx` e il suo yaml sono quelli già in
   `<server-data>\plate-models\ocr\` (stesso sha256 del banco).
2. Ricompila `plate_worker.exe`: l'exe in produzione non legge `worker.json`, non produce i
   campi nuovi e non accetta `image_hr`. Venv Python 3.13 (come l'exe attuale) con
   `fast-alpr[onnx]>=0.4,<0.5` e `pyinstaller`, poi
   `pyinstaller plate_worker.spec --workpath <build>\build --distpath <build>\dist`.
   Nessuna dipendenza nuova: la dimensione deve restare quella di `<server-data>\plate-worker\`
   (exe 8.7 MB più `_internal`).
3. Ricompila anche il server LocalCamHub (`plate_recognition.py`, `plate_backfill.py`,
   `plate_live_postprocess.py`, `plate_secondpass.py`, `plate_frame_prep.py`): il server
   attuale non manda `image_hr`, scarta col minimo detector/OCR e taglierebbe le righe
   lunghe. I due pezzi si possono pubblicare in qualunque ordine: server nuovo con exe
   vecchio si comporta come oggi; exe nuovo con server vecchio pure (stesso `confidence`).
4. Deploy dell'exe e del server con la procedura del proprio impianto, con verifica dello sha256.
5. Copia `yolo-v9-t-640-license-plates-end2end.onnx` in
   `<server-data>\plate-models\detector\` (il t-384 resta) e crea
   `<server-data>\plate-models\worker.json` uguale all'esempio.
6. Al riavvio la riga `ready` deve riportare `engine.detector` t-640 e
   `capabilities.image_hr: true`.
7. Rianalisi: avviare un **Recupero storico** (fino a 7 giorni). I video già certificati
   con l'exe precedente hanno un'impronta diversa e vengono rianalizzati una volta
   (`historical_engine_reanalysis` nella diagnostica); i video SD già in archivio non vengono
   riscaricati.
8. Per tornare indietro basta cancellare o rinominare `worker.json` (tornano t-384 e
   xs_v2, sempre con `image_hr`); l'exe precedente resta in `old\`.

## Campi opzionali delle letture

Per ogni elemento di `items`, oltre a `plate`, `confidence`, `box` e `snapshot`:

- `ocr_confidence`: media OCR su tutti gli slot del modello (è il valore che entra nel minimo).
- `detector_confidence`: confidenza del box.
- `char_probs[i]`: probabilità del carattere scelto in `plate[i]`.
- `alternatives[i]`: le prime 3 coppie `[carattere, probabilità]` della posizione `i`,
  in ordine decrescente, solo `A-Z`/`0-9`. La prima coincide con `plate[i]`. Le
  probabilità sono quelle del modello, non rinormalizzate: il carattere di riempimento
  `_` è escluso.

`char_probs` e `alternatives` mancano se il motore OCR non espone le probabilità per
posizione (per esempio con una versione diversa di fast-plate-ocr): il worker allora
ricade sull'OCR originale. Su 3000 ritagli reali il decodificatore del worker ha dato
testo e confidenza identici a `DefaultOCR.predict`.
