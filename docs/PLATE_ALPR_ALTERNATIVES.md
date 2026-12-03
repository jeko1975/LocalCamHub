# Alternative ALPR alla famiglia fast-alpr (targhe italiane, CPU, offline)

Stato: valutazione del 2026-11-26. Ambito: modelli e librerie **fuori** dalla famiglia
fast-alpr / fast-plate-ocr / open-image-models (quella e' confrontata a parte). Nessuna
targa reale, immagine, fotogramma o peso e' nel repository: qui ci sono solo numeri aggregati.

## 1. Ricerca

Requisiti: offline, solo CPU su Windows, runtime leggero (onnxruntime preferito, niente torch
se evitabile), licenza compatibile con GPL-3.0-only, buona resa su targhe europee/italiane
(formato `AA999AA`) anche di notte.

Legenda licenza: **OK** = permissiva o GPL-3.0; **AGPL** = combinabile con GPL-3.0 (sez. 13)
ma estende l'obbligo di fornire il sorgente agli utenti via rete; **NO** = non commerciale,
riservata o assente.

| Progetto | Cosa e' | Licenza | Dimensione | Runtime | Manutenzione | Prob. per carattere | Note per noi |
|---|---|---|---|---|---|---|---|
| [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR) PP-OCRv5 rec (`en_PP-OCRv5_mobile_rec`, `latin_PP-OCRv5_mobile_rec`) | Riconoscitore di righe di testo CTC (SVTR-LCNet) | OK Apache-2.0 | 7,8 MB ONNX | onnxruntime (conversione [paddle2onnx](https://huggingface.co/monkt/paddleocr-onnx)) | attivo (v5, 2025) | si' (softmax per passo CTC) | Testo generico, non specifico targhe; nessun detector targhe incluso |
| [RapidOCR](https://github.com/RapidAI/RapidOCR) | Impacchettamento ONNX di PP-OCR (det+cls+rec) | OK Apache-2.0 | 10-20 MB | onnxruntime | attivo | si' (interno) | Il detector di testo e' inutile sulle targhe piccole; basta il solo rec sopra |
| [OpenALPR](https://github.com/openalpr/openalpr) 2.3.0 (`-c eu -p it`) | Pipeline completa classica: cascata LBP + segmentazione + Tesseract + pattern per paese (`it @@###@@`) | **AGPL**-3.0 | 37 MB zip (exe+DLL, OpenCV 3.0) | nativo Win64, VC++ 2015 | **fermo dal 2016-2018** (poi commerciale Rekor) | top-N candidati con confidenza, non per carattere | Unico progetto aperto con pattern italiano gia' pronto |
| [morsetechlab/yolov11-license-plate-detection](https://huggingface.co/morsetechlab/yolov11-license-plate-detection) | Detector YOLOv11 n/s/m/l/x addestrato su ~10k immagini Roboflow | **AGPL**-3.0 (eredita Ultralytics) | n 10,5 MB / s 37,8 MB ONNX | onnxruntime (ONNX gia' esportato) | 2025 | n/a (detector) | Dataset misto, non europeo; metriche dichiarate con contaminazione train/test |
| [Ultralytics](https://github.com/ultralytics/ultralytics) YOLOv8-11 (addestramento proprio) | Framework detector | **AGPL**-3.0 (o licenza commerciale) | - | torch per addestrare, ONNX per inferenza | attivo | n/a | Solo se si addestra un detector proprio |
| [YOLOX](https://github.com/Megvii-BaseDetection/YOLOX), [RT-DETR](https://github.com/lyuwenyu/RT-DETR) | Detector generici | OK Apache-2.0 | - | ONNX esportabile | YOLOX fermo, RT-DETR attivo | n/a | Nessun peso pubblico affidabile per targhe europee: servirebbe addestrarli (strada pulita di licenza per un detector proprio) |
| [EasyOCR](https://github.com/JaidedAI/EasyOCR) | OCR CRNN (ResNet/VGG + LSTM + CTC), 80+ lingue | OK Apache-2.0 | ~100 MB modelli + **torch** (~700 MB installato) | torch CPU | ultima release 1.7.2 (2024-09) | ricavabile (CTC) | Pesante per un worker; generico, non targhe |
| [OnnxTR](https://github.com/felixdittrich92/OnnxTR) (docTR in ONNX) | OCR documentale: CRNN, PARSeq, ViTSTR | OK Apache-2.0 | 10-100 MB | onnxruntime, Python >= 3.11 | attivo (0.10) | si' (CRNN) | Modelli addestrati su documenti (docTR); non provato, PP-OCR e' gia' risultato inferiore a cct |
| [nomeroff-net](https://github.com/ria-com/nomeroff-net) | Pipeline ANPR (YOLOv8 + keypoint + OCR RNN per regione, incl. `eu`) | OK GPL-3.0 | centinaia di MB di modelli + torch | torch | attivo (v4) | ricavabile | Pesante; classificatore tarato soprattutto su targhe ucraine; i modelli migliori sono nella versione commerciale |
| [HyperLPR3](https://github.com/szad670401/HyperLPR) | Pipeline completa leggera | OK Apache-2.0 | ~10 MB | onnxruntime | attivo | si' | **Solo targhe cinesi**: inutilizzabile |
| [LPD-YuNet (OpenCV Zoo)](https://huggingface.co/opencv/license_plate_detection_yunet) | Detector targhe minuscolo | OK Apache-2.0 | pochi MB | OpenCV DNN | 2023 | n/a | Addestrato su targhe cinesi, il modello stesso avverte che altrove rende poco |
| LPRNet ([sirius-ai/LPRNet_Pytorch](https://github.com/sirius-ai/LPRNet_Pytorch) e derivati) | OCR targhe senza segmentazione | variabile, spesso assente | ~2 MB | torch/ONNX | fermo | si' (CTC) | Pesi pubblici solo cinesi; architettura valida se si addestra |
| [EULPR (0xnu)](https://0xnu.github.io/eulpr) | Detector "europeo" + EasyOCR | **NO** ("All Rights Reserved" / MIT modificata) | ? | ultralytics + torch | 2025 | - | Escluso per licenza |
| [MareArts ANPR](https://github.com/MareArts/MareArts-ANPR), Plate Recognizer, Rekor | ANPR UE commerciali | **NO** commerciale | - | - | - | - | Esclusi |
| TrOCR fine-tuned su targhe (Hugging Face) | OCR transformer | varie | 300+ MB | torch | - | si' | Troppo pesante per CPU a 1 thread |

Dataset per targhe italiane pronti con pesi: **nessuno trovato** con licenza chiara. Le strade
realistiche sono i modelli generici europei sopra o un addestramento/fine-tuning su ritagli
nostri etichettati.

## 2. Banco di prova

- **Fotogrammi**: 977 fotogrammi da 19 clip scelte a caso (seme fisso) tra le registrazioni di
  `cam-ip-plate-a-1` dal 30-10 all'8-11, i primi 40 s di ogni clip a 2 fps. Sorgente 4K HEVC
  (3840x2160). Tutte le pipeline ricevono la copia a **1920 px**, cioè quello che oggi
  `plate_backfill.py` passa al worker (`scale=w=min(1920,iw)`), con ROI intera e modalità
  storica a **5 viste** (intero + 4 riquadri al 60%, come `_historical_detail`). Le varianti
  `_4k` usano lo stesso box ma leggono il ritaglio dal fotogramma 4K.
- `cam-ip-plate-b-1`: in `<nvr>\plate-b` c'è solo una cartella vuota, quindi
  **non è stata valutata**.
- **Baseline**: `<server-data>\plate-worker\plate_worker.exe` di produzione, usato in sola lettura
  tramite il suo protocollo pipe. Accanto c'è una mia reimplementazione ONNX dello stesso
  detector+OCR, che riproduce l'eseguibile: 345 contro 361 letture, 89,9% contro 88,4% nel
  formato, e lo stesso numero di letture esatte sul campione etichettato (23 contro 25).
- **Etichette**: ho etichettato a mano 108 ritagli presi da 82 tracce (detector di produzione e
  YOLOv11s), guardandoli dal 4K. Sono 38 targhe leggibili, appartenenti a 6 veicoli diversi,
  10 targhe illeggibili e 60 oggetti che non sono targhe (calandre, loghi, scritte sui
  tosaerba). Le etichette restano in `<work>\_alpr_alt\` e non sono nel repository. Il
  campione è **piccolo** e pesato sui veicoli parcheggiati: i numeri indicano una tendenza,
  non danno una stima precisa.
- **Metriche**:
  - *formato*: quota di letture che rispettano `^[A-HJ-NPR-TV-Z]{2}[0-9]{3}[A-HJ-NPR-TV-Z]{2}$`;
  - *coerenza*: per ogni traccia di almeno 3 letture (stessa clip, fotogrammi consecutivi,
    IoU >= 0,3), la quota di letture uguali alla lettura più frequente;
  - *CPU*: tempo CPU del processo per fotogramma, 1 thread onnxruntime come in produzione;
  - *accettate*: letture con confidenza OCR >= 0,8 e nel formato italiano (regola proposta più
    sotto).

## 3. Risultati

### La soglia di confidenza dipende dal detector, non dall'OCR

Sulle 345 letture del detector di produzione:

| | media | quota >= 0,8 |
|---|---|---|
| confidenza detector YOLOv9-t | 0,66 | **0,9%** |
| confidenza OCR cct, ritaglio 1920 | 0,93 | 89,9% |
| confidenza OCR cct, ritaglio 4K | 0,95 | 91,0% |

Il worker restituisce `min(detector, OCR)`, e il chiamante scarta tutto ciò che sta sotto 0,8.
Così quasi ogni lettura viene buttata a causa del detector: è la causa principale dei "1356
scartati per confidenza" della scansione SD. Il detector dice "questa è una targa", non "la
lettura è giusta". Lo stesso vale per i detector alternativi: YOLOv11 non arriva mai a 0,8 su
queste immagini (media 0,49-0,60).

### Tabella comparativa (977 fotogrammi; 38 targhe etichettate; 60 non-targhe etichettate)

| Pipeline | CPU ms/fot. | Mem. picco | Letture | Formato IT | Coerenza tracce | Etich. lette | **Esatte** | Caratteri giusti | Accettate (corrette) | Letture su non-targhe |
|---|---|---|---|---|---|---|---|---|---|---|
| **Produzione** `plate_worker.exe` (YOLOv9-t + cct, 1920) | 141 | 147 MB | 361 | 88,4% | 0,67 | 36 | 25 (66%) | 86,9% | 3 (3)¹ | 11 (1 nel formato) |
| YOLOv9-t + cct (stessi modelli), ritaglio 1920 | 122 | 230 MB² | 345 | 89,9% | 0,61 | 36 | 23 | 86,5% | 32 (23) | 11 |
| **YOLOv9-t + cct, ritaglio 4K** | 122 (+~50 ms per decodificare il 4K) | 230 MB² | 345 | 90,4% | 0,74 | 36 | **30 (79%)** | **97,6%** | **35 (30)**; con min. carattere >= 0,6: 31 (29) | 10 (0) |
| YOLOv9-t + PP-OCRv5 en, ritaglio 4K | 124 | 230 MB² | 374 | 50,3% | 0,40 | 30 | 12 | 71,0% | 14 (11) | 12 |
| YOLOv9-t + PP-OCRv5 latin, 4K, correzione formato | 124 | 230 MB² | 376 | 67,6% | 0,57 | 34 | 16 | 71,0% | 19 (16) | 13 |
| YOLOv11n (5 viste) + cct, 4K | 296 | 268 MB² | 464 | 72,6% | 0,74 | 36 | **33 (87%)** | 98,8% | 36 (33) | 5 (0) |
| YOLOv11s (5 viste) + cct, 4K | 806 | 350 MB² | 393 | 95,9% | 0,97 | 35 | 30 | 98,0% | 35 (30) | **0** |
| YOLOv11s (1 vista) + cct, 4K | 165 | 348 MB² | 236 | 98,7% | 0,80 | 23 | 21 | 95,0% | 22 (21) | **0** |
| YOLOv11s (1 vista) + PP-OCRv5 en, 1920 | 166 | 348 MB² | 213 | 12,2% | 0,31 | 17 | 4 | 32,8% | 3 (3) | 0 |
| OpenALPR 2.3.0 `-c eu -p it` | 165 + ~300 di avvio | n.m. | **7** | 14,3% | - | 2 | 1 | 50% | 0 | 0 |

¹ Con la regola attuale, `min(detector, OCR) >= 0,8`.
² Il processo di prova teneva caricati tre OCR e il fotogramma 4K: la memoria di un worker con
un solo OCR è più bassa.

La correzione di formato (in ogni posizione, il carattere ammesso più probabile tra le
alternative) aiuta poco con cct, che è già quasi sempre nel formato. Su PP-OCR alza la quota
nel formato ma non le letture esatte.

### Cosa dicono i numeri

1. **Nessun OCR fuori dalla famiglia fast-plate-ocr batte `cct_xs_v2_global`.** PP-OCRv5
   (Apache-2.0) è un buon OCR di testo, ma sulle targhe piccole sbaglia molti più caratteri
   (71% giusti contro 97,6%) e spesso ne legge in più o in meno: il formato è rispettato solo
   nel 50-68% dei casi. A parità di ritaglio legge esatte da un terzo a metà delle targhe di
   cct, con una coerenza fra fotogrammi molto peggiore. OpenALPR (cascata LBP del 2016) non
   trova quasi nessuna targa a questa scala.
2. **La leva più grande non è il modello ma la risoluzione del ritaglio.** Leggere il ritaglio
   dal 4K invece che dal 1920 porta le letture esatte da 23 a 30 su 38 e i caratteri giusti
   dall'86,5% al 97,6%, a costo modelli invariato. Il box mediano del detector a 1920 px è
   largo 72 px: l'OCR lavora su targhe larghe 48-72 px, in pratica alla sua soglia minima.
3. **Detector alternativi (YOLOv11, AGPL-3.0)**: YOLOv11n a 5 viste dà +3 letture esatte e
   dimezza le letture su non-targhe, ma costa 2,4 volte la CPU e cambia licenza. YOLOv11s a
   una vista è il più "pulito": 0 letture su non-targhe e 95% di letture corrette tra quelle
   accettate, ma manca il 40% delle targhe etichettate.
4. **Regola di accettazione**: con la confidenza OCR al posto di `min(detector, OCR)` le letture
   accettate passano da 3 a 35 su 38, di cui 30 corrette. Per togliere le 5 sbagliate servono
   il voto fra fotogrammi della stessa traccia (lavoro di un altro agente) e la soglia sul
   carattere più debole (>= 0,6: 31 accettate, 29 corrette).

## 4. Raccomandazione

**Tenere detector e OCR della famiglia attuale** (YOLOv9-t open-image-models + `cct_xs_v2_global`,
entrambi MIT) e cambiare due cose intorno:

1. **OCR sul ritaglio a piena risoluzione.** Il detector continua a girare sull'immagine a
   1920 px (resta veloce), mentre OCR e miniatura leggono lo stesso box dal fotogramma 4K. Il
   costo CPU in più è la sola gestione del 4K: nella prova dell'adattatore ~50 ms per
   fotogramma, tra trasferimento e decodifica. Si può ridurre passando il 4K solo per i
   fotogrammi con proposte.
2. **Confidenza della lettura = confidenza OCR**, con il detector solo come filtro (0,45, come
   oggi). In più va restituita la probabilità per carattere, in modo che chi decide possa
   chiedere un carattere minimo >= 0,6 e il voto sulla traccia.

Le alternative esterne non entrano: PP-OCRv5, EasyOCR, OnnxTR e nomeroff-net non portano
accuratezza, e le ultime tre richiedono torch o modelli pesanti. OpenALPR è inutilizzabile a
questa scala. **YOLOv11n/s** sono l'unico miglioramento reale di rilevamento, ma sono
**AGPL-3.0**. Il worker è un processo separato e i pesi sono dati, però la combinazione con un
servizio raggiungibile in rete rende applicabile la sezione 13. Da adottare solo con una
decisione esplicita del proprietario; se servirà un detector migliore, la strada pulita è
addestrarne uno (YOLOX/RT-DETR Apache-2.0) su ritagli nostri.

Costo CPU stimato della raccomandazione: ~120-140 ms per fotogramma in modalità storica
(come oggi), più ~50 ms per decodificare il 4K. Memoria: come il worker attuale più un
fotogramma 4K (~25 MB).

## 5. Integrazione: `plate_worker_alt.py`

Avvia l’adattatore dalla root con
`python -m localcamhub_app.plates.plate_worker_alt --models <cartella-modelli>`.

- usa solo onnxruntime, OpenCV e NumPy. Detector (`yolo_v9_e2e` o `ultralytics`) e OCR (`slots`
  stile fast-plate-ocr, oppure `ctc` stile PP-OCR) si compongono in `alt_engine.json`, accanto
  ai modelli in `--models`;
- mantiene lo stesso protocollo pipe JSON: riga `ready` con `capabilities`, richieste con
  `image`, `roi`, `_historical_detail`, `_debug_metrics`, ed errore generico
  `{"error": "Analisi non disponibile."}`;
- aggiunge il campo di richiesta opzionale `image_hr` (stesso fotogramma a piena risoluzione:
  rapporto verificato, al massimo 6 MB) e la capability `image_hr: true`;
- per ogni lettura, oltre a `plate`, `confidence`, `box` e `snapshot`, restituisce i campi
  opzionali concordati: `char_probs[i]` (probabilità del carattere scelto) e `alternatives[i]`
  (fino a 3 `[carattere, probabilità]`). Aggiunge anche `detector_confidence`, `ocr_confidence`
  e `min_char_prob`;
- `"score": "ocr"` (predefinito) oppure `"min"`, che restituisce esattamente la regola attuale.

Prova reale sui 101 fotogrammi etichettati (venv separato, modelli di produzione in sola
lettura): senza `image_hr` 23 letture esatte su 38, come il worker attuale; con `image_hr` 31
esatte, 36 accettate di cui 31 corrette, nessun errore di protocollo, ~0,14-0,20 s per
fotogramma. I test `test_plate_worker_alt.py` usano un motore finto e nessun modello.

Per portarlo in produzione:

1. il chiamante (`plate_backfill.py` / `plate_secondpass.py`) deve estrarre anche il fotogramma
   a piena risoluzione e passarlo in `image_hr`, oppure ricavare dal 4K solo i ritagli; serve
   un limite di riga a 12 MB;
2. la regola di accettazione deve usare `confidence` (OCR), insieme a `min_char_prob` e al voto
   sulla traccia, invece di `min(detector, OCR) >= 0,8`;
3. bisogna compilare l'exe PyInstaller senza fast-alpr / open-image-models (più piccolo) e
   mettere `alt_engine.json` accanto ai modelli in `<server-data>\plate-models`. Deploy con la
   procedura dello staging, mai copiando a mano;
4. la valutazione va ripetuta sulla seconda telecamera quando avrà registrazioni.

Script, etichette e risultati grezzi: `<work>\_alpr_alt\` (fuori dal repository).
