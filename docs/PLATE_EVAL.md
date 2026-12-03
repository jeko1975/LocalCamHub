# Valutazione end-to-end del riconoscimento targhe

Misura del 2026-11-27 sui video reali di `cam-ip-plate-a-1`, letti in sola lettura da
`<nvr>\plate-a` e decodificati in memoria. Qui ci sono solo numeri aggregati: targhe,
fotogrammi, ritagli, etichette e risultati grezzi restano fuori dal repository
(`<work>\_alpr_alt\`, `<work>\_plate_eval\` e la cartella di lavoro della sessione).
`cam-ip-plate-b-1` non ha video su `<nvr>\plate-b` e non è misurata.

## Pipeline misurata

Nel checkout attuale il worker sorgente si avvia dalla root con
`python -m localcamhub_app.plates.plate_worker --models <cartella-modelli>`.

È quella del codice di questo ramo, senza scorciatoie:

1. FFmpeg con gli argomenti di produzione (`-threads 1`, `fps=1/1`, mjpeg `-q:v 3`) ma
   **senza** `scale`: fotogramma nativo 3840x2160, in media 1,97 MB (massimo 2,78 MB).
2. `plate_frame_prep.native_pair`: copia a 1920x1080 per il detector e per il fotogramma
   salvato (in media 0,81 MB), nativo invariato in `image_hr`.
3. `plate_worker.py` dal sorgente, nel venv `<work>\_venv_anpr` (fast-alpr 0.4.0,
   onnxruntime CPU, 1 thread), come processo separato sul protocollo pipe, con
   `worker.json`, modalità dettaglio a 5 viste (`_historical_detail`) come la scansione SD.
4. `Recognition.record` reale su un database temporaneo, configurazione di produzione
   (`confidence` 0,8, `confirmations` 2, `interval` 1, `it_standard`, ROI intera), nel
   ramo storico (fonte, deduplica e quote come il recupero SD).

## Banco

- 70 clip: le 25 della scansione microSD di produzione del 12/11 (05:22-07:54), 26 clip
  di campione scelte a caso con seme fisso (14 di giorno, 8 di notte, 4 al crepuscolo)
  e le 19 clip del banco con le etichette manuali (`docs/PLATE_ALPR_ALTERNATIVES.md`).
  Al massimo i primi 60 s (40 s per le clip etichettate).
- 3002 fotogrammi a 1 fps: 2016 di giorno e 986 di notte. "Notte" sono le clip notturne
  del campione e quelle all'alba o al crepuscolo con luminanza media sotto 128 (sulle
  clip di produzione: 05:22-06:55).
- Verità:
  - **etichette manuali**: 108 ritagli di 6 veicoli (38 targhe leggibili, 10 illeggibili,
    60 oggetti che non sono targhe);
  - **pseudo-verità a 4K**: per ogni box di qualunque detector, testo su cui concordano
    almeno 2 OCR su 3 (cct_xs_v2, cct_s_v2, cct_s_v1) sul ritaglio nativo, nel formato
    `AA999AA`.
  - Una targa salvata è **corretta** se è la lettura dominante del suo veicolo nella clip:
    almeno 3 box della verità e nessuna variante di un carattere con più box. Altrimenti è
    **spuria**. Ogni spuria è stata confrontata con la verità: sono tutte varianti di un
    carattere (M/H, B/D, C/G) di una targa vera, etichettata a mano.
  - Le targhe presenti sono 44 coppie veicolo-clip (25 di giorno, 19 di notte); 29
    confermate da etichetta manuale.
- I tempi sono CPU del processo su un i9-14900K virtualizzato a 2 core, con altri
  carichi: contano i rapporti.

## Prima: perché non si salvava niente

Con la regola precedente (`min(detector, OCR) ≥ 0,8`) e la pipeline precedente (1920 px,
t-384, cct_xs_v2) lo stesso banco salva **2** targhe corrette su 44, e **0** sulle 25 clip
della scansione di produzione (come in produzione: 1605 candidati, nessun salvataggio).
Il detector supera 0,8 in meno del 4% delle letture.

## Soglia sul carattere più debole (per lettura)

t-640 + cct_xs_v2 sul ritaglio nativo, letture nel formato con confidenza OCR ≥ 0,8, al
variare della soglia su `min(char_probs)`. "Sbagliate" = testo diverso dalla
pseudo-verità del box; "etichettate" = letture su ritagli etichettati a mano.

| min(char_probs) ≥ | Accettate | Giuste | Sbagliate | Senza verità | Etichettate: accettate / giuste |
|---|---|---|---|---|---|
| 0 (solo OCR medio) | 1781 | 1664 | 86 | 29 | 42 / 34 |
| 0,6 | 1686 | 1635 | 39 | 11 | 37 / 33 |
| 0,8 | 1608 | 1584 | 19 | 4 | 31 / 30 |
| **0,9** | **1572** | **1561** | **9** | **1** | **30 / 29** |
| 0,95 | 1537 | 1527 | 8 | 1 | 26 / 25 |
| regola precedente `min(det, OCR) ≥ 0,8` | 277 | 229 | – | – | – |

La confidenza OCR media (anche sugli slot di riempimento) passa quasi tutto; il carattere
più debole separa. A 0,9 la quota di letture sbagliate scende allo 0,6% perdendo il 12%
delle letture; sotto 0,9 gli errori raddoppiano a ogni gradino.

## Criterio di conferma (end-to-end, simulato)

Codice reale di worker e server rigiocato sulle inferenze registrate (t-640 + cct_xs_v2,
ritaglio nativo). Targhe salvate corrette / spurie su 44 presenti:

| min(char_probs) ≥ | `exact` | `consensus` |
|---|---|---|
| 0,5 | 39 / 11 | 38 / 1 |
| 0,6 | 39 / 11 | 38 / 1 |
| 0,7 | 38 / 9 | 36 / 2 |
| 0,8 | 37 / 6 | 37 / 0 |
| **0,9** | 37 / 5 | **35 / 0** |
| 0,95 | – | 33 / 0 |

Con il punteggio OCR `exact` salva, accanto alla targa giusta di un veicolo fermo, le
sue varianti di un carattere quando compaiono su due fotogrammi: le 5 spurie a 0,9 sono
tutte varianti della targa dello stesso veicolo parcheggiato (4 di notte). `consensus` vota per posizione sulla
traccia e non emette mai una seconda targa per lo stesso veicolo. Scelta:
**`decision` predefinito `auto`** (consenso per le letture con punteggio OCR, `exact` per
l'exe precedente, che resta invariato) e **`MIN_CHAR_PROB` = 0,9**: 0,8 dà due targhe in
più sul banco ma confina con 0,7, che ha già spurie; 0,9 resta a zero spurie con tutti i
modelli misurati tranne t-640 con gli OCR S (una spuria ciascuno).

## Modelli (end-to-end simulato, `auto`, 0,9)

| Detector + OCR (ritaglio nativo) | Corrette | Spurie | Letture esatte per box | ms CPU di inferenza per fotogramma |
|---|---|---|---|---|
| t-384 + cct_xs_v2 | 31 | 0 | 92,9% | 178 |
| t-384 + cct_s_v2 | 30 | 0 | 95,1% | 194 |
| **t-640 + cct_xs_v2** | **35** | **0** | 94,7% | 408 |
| t-640 + cct_s_v2 | 35 | 1 | 92,0% | 430 |
| t-640 + cct_s_v1 | 35 | 1 | 88,8% | 450 |
| t-640 + cct_xs_v2 sul ritaglio a 1920 | – | – | 76,8% | 368 |

ms CPU di inferenza: detector (72,8 ms per vista per t-640, 26,6 per t-384, 5 viste),
OCR per ritaglio (3,0 ms xs_v2, 19,3 s_v2, 34,9 s_v1), riduzione del fotogramma (26 ms) e
decodifica del nativo nei fotogrammi con candidati (26 ms). Il ritaglio nativo porta
cct_xs_v2 dal 76,8% al 94,7% di letture esatte. Scelti **t-640 e cct_xs_v2** (vedi
[PLATE_MODELS.md](PLATE_MODELS.md)).

Costo della pipeline nativa oltre al worker: FFmpeg 146 ms per fotogramma contro 123 con
`scale` (codifica mjpeg a 4K), `native_pair` 26 ms nel server; byte sulla pipe verso il
worker circa 3,7 MB per fotogramma in base64.

## Misura finale con il worker sorgente

`plate_worker.py` come processo (venv), `worker.json` dell'esempio (t-640, cct_xs_v2,
soglia 0,45), FFmpeg reale su `Y:`, `decision` predefinito (`auto`), `MIN_CHAR_PROB` 0,9,
configurazione di produzione (`confirmations` 2). 3002 fotogrammi, nessun errore del
worker, 5 chiamate al detector per fotogramma.

| | Fotogrammi | Letture salvate | Corrette | Spurie | Targhe trovate / presenti |
|---|---|---|---|---|---|
| Giorno | 2016 | 20 | 19 | 1 | 18 / 25 |
| Notte | 986 | 18 | 18 | 0 | 17 / 19 |
| **Totale** | 3002 | **38** | **37** | **1** | **35 / 44** |

Prima (pipeline e regola precedenti, stesso banco): 2 targhe salvate, nessuna sulle clip
della scansione di produzione.

L'unica spuria è una variante di un carattere (E/F) della targa di un veicolo fermo: i
primi due fotogrammi della clip la leggono sbagliata con confidenza alta, la traccia la
emette subito con 2 conferme, e i 28 fotogrammi successivi, che votano la targa giusta,
finiscono in `consensus_conflict` (una traccia non emette mai una seconda targa). La
stessa clip con `confirmations` 3 salva la targa giusta. Sulle inferenze registrate, 3
conferme costano 1-2 targhe corrette su 35-37 (con due campionamenti diversi delle clip
etichettate) e non introducono spurie: è la leva da usare se anche una variante ogni
40 letture è troppa. Il predefinito resta 2 (`confirmations` è una scelta del pannello);
la misura completa con 3 conferme non è stata ripetuta col worker reale.

Costo CPU per fotogramma, misurato sui processi: worker 401 ms (detector t-640 a 5 viste
più OCR e decodifica del nativo), FFmpeg 169 ms, server 33 ms (riduzione del fotogramma e
`record`). Tempo reale: 571 ms per fotogramma su 2 core, quindi sotto la cadenza di 1
fotogramma al secondo. Per confronto, con la pipeline precedente FFmpeg costa circa 123 ms
e il worker di produzione (t-384) circa 140 ms per fotogramma.

Contatori del server (aggregati, senza testo): 1652 letture del worker, 1081 deduplicate
entro 60 s, 206 rifiutate per confidenza dopo il voto, 75 per formato, 28 conflitti di
traccia, 104 in attesa di conferma.

## Limiti

- Il campione è piccolo: 44 targhe, molte di veicoli fermi (lo stesso veicolo compare in
  più clip); le spurie si concentrano proprio su quelli.
- La pseudo-verità usa gli stessi OCR che si confrontano; le etichette manuali sono poche.
  Le spurie, però, sono tutte varianti di un carattere di una targa etichettata.
- Una sola telecamera; `plate-b` va misurata quando avrà video.
- I tempi vengono da una macchina diversa dal server.
