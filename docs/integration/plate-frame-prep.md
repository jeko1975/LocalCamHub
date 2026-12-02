# Pre-elaborazione dei fotogrammi targhe (`plate_frame_prep.py`)

Stato (2026-11-27): **secondo passaggio NON adottato, modulo disponibile ma spento**.
La produzione ha scelto un'altra via per leggere i pixel nativi: il campo `image_hr` del
worker (vedi [docs/PLATE_EVAL.md](../PLATE_EVAL.md)). FFmpeg decodifica alla risoluzione della
telecamera, `plate_frame_prep.native_pair` riduce ogni fotogramma a 1920 px per il detector e
per il fotogramma salvato, e il worker legge il ritaglio dell'OCR dal nativo nella stessa
chiamata. Così il secondo giro di richieste al worker descritto sotto è inutile: niente
`refine`, niente `FRAME_PREP`. `RECOMMENDED`, `split_frame` e `second_pass_requests` restano
nel modulo solo per prove offline; il diff qui sotto è storico e non va applicato.

## Cosa dice la misura

### Dove si perde la lettura

La confidenza che `record()` confronta con la soglia 0,8 è `min(confidenza OCR, confidenza detector)`
(`plate_worker.recognize`). Sui 669 fotogrammi misurati (primo passaggio identico alla produzione):

| | conteggio | media | sotto 0,8 |
|---|---:|---:|---:|
| confidenza **detector** | 388 | 0,695 | 386 |
| confidenza OCR | 388 | 0,988 | 5 |

A bloccare non è l'OCR: è il **detector**. Lavora a 384 px e vede la targa piccola. Le telecamere
registrano a **3840×2160**, FFmpeg riduce a 1920 e la targa misura circa 51×18 px. Nel riquadro
da 384 px del detector, anche con le cinque viste del profilo dettagliato, restano circa 17 px di
larghezza. Il punteggio si ferma intorno a 0,70 (mediana 0,699, massimo 0,759).

### Banco di misura

- Il banco comune in `<work>\_plate_eval\` non era ancora disponibile. Ho fatto una misura
  minima mia, con i fotogrammi in `<work>\_plate_eval\prep\` (fuori dal repo).
- Clip: i 13 video microSD di `cam-ip-plate-a-1` già passati dalla scansione (12/11, dalle
  04:22 alle 07:20 UTC). Sono 669 fotogrammi a 1 fps: 336 col buio (6 clip), 333 di giorno (7 clip).
  `<nvr>\plate-b` oggi **non ha video**: la seconda telecamera non è misurata.
- Worker: `<server-data>\plate-worker\plate_worker.exe` con `<server-data>\plate-models`, eseguito
  in locale, primo passaggio con `_historical_detail` come la scansione SD.
- Regole del conteggio uguali a `Recognition._record`: formato `it_standard`, confidenza ≥ 0,8,
  2 conferme entro 15 s. "Salvate" = coppie distinte (clip, targa) confermate.
- Il campione è dominato da **un veicolo fermo di notte**: la stessa targa in 6 clip. Di giorno
  passano veicoli sulla strada e le targhe leggibili sono quasi assenti. I numeri dimostrano bene il
  meccanismo (detector su targa piccola). Sui veicoli in transito dicono poco: vanno confermati sul
  banco comune quando sarà pronto.
- Correttezza senza verità di riferimento: "coerenza" = quota delle letture accettate uguali alla
  lettura più frequente della clip. Nelle 6 clip notturne la lettura più frequente è la stessa
  targa: letture indipendenti che concordano.

### Numeri aggregati prima/dopo

Il secondo passaggio rianalizza col worker il ritaglio intorno a ogni box del primo passaggio,
ingrandito a 640 px di larghezza, al massimo 4 volte.

| Variante | candidati | scarto formato | scarto confidenza | accettati | salvate | testi distinti accettati | coerenza | mediana miglior punteggio |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **Produzione** (1920, dettaglio) | 242 | 5 | 237 | **0** | **0** | 0 | – | 0,699 |
| Fotogramma 4K intero al worker | 232 | 5 | 227 | 0 | 0 | 0 | – | 0,691 |
| Contrasto/nitidezza `auto` sul fotogramma intero | 250 | – | – | 0 | 0 | 0 | – | 0,694 |
| 2° passaggio, ritaglio dal **1920**, margine default | 242 | 10 | 144 | 88 | 9 | 14 | 0,875 | 0,781 |
| 2° passaggio, ritaglio dal **4K**, margine default (0,6/1,2) | 242 | 9 | 32 | 201 | 6 | 10 | 0,985 | 0,864 |
| 2° passaggio 4K, margine medio (0,4/0,8) | 242 | 5 | 120 | 117 | – | 8 | 1,0 | 0,803 |
| 2° passaggio 4K, margine largo (1,5/3,0) | 242 | 7 | 10 | 225 | 7 | 10 | 0,987 | 0,873 |
| **2° passaggio 4K, margine stretto (0,25/0,5)** | 242 | 5 | 19 | **218** | **6** | **8** | **1,0** | 0,883 |
| idem, ritaglio a 384 px invece di 640 | 242 | 5 | 19 | 218 | – | 8 | 1,0 | 0,883 |
| idem a 1024 px (margine default) | 242 | 10 | 32 | 200 | 6 | 10 | 0,985 | 0,864 |
| 2° passaggio 4K + contrasto `auto` sul ritaglio | 242 | 8 | 33 | 201 | 6 | 9 | 0,99 | 0,864 |
| 2° passaggio 4K + contrasto `always` sul ritaglio | 242 | 29 | 18 | 195 | **10** | **16** | **0,892** | 0,887 |
| **Percorso completo del modulo** (`split_frame` + `second_pass_requests` + `RECOMMENDED`) | 258 | 15 | 26 | **217** | **6** | – | – | – |

Note:
- Le 6 letture salvate con le impostazioni consigliate sono tutte la stessa targa (veicolo fermo),
  una per clip notturna: **nessuna lettura salvata diversa o inventata**. Restano due letture
  diurne singole (una per clip, sulla strada), non confermate e quindi non salvate.
- Il ritaglio va preso dal **4K**. Preso dal 1920 alza anche le letture sbagliate: 14 testi
  distinti, coerenza 0,875 e 3 salvataggi in più che non sono il veicolo fermo.
- La confidenza del detector sul ritaglio 4K sale da 0,695 a 0,85-0,88 di media; l'OCR resta a 0,99.
- Il margine conta: i punteggi stanno appena sopra 0,8 e il margine medio ne perde metà. Il
  margine stretto e quello largo vanno entrambi bene; consiglio lo stretto, l'unico con coerenza
  1,0 e nessun testo spurio. Da riconfermare sul banco comune.
- Contrasto/nitidezza: nessun guadagno in `auto`, peggiora in `always` (più testi spuri):
  **spento**. Di notte queste telecamere riprendono a colori con illuminazione, non in IR slavato.

### Scelta dei fotogrammi

Estrazione a 3 fps, cioè 2015 fotogrammi, tutti analizzati col primo passaggio:

| Campionamento | fotogrammi analizzati | fotogrammi diurni con candidati | candidati diurni | accettati diurni (1° passaggio) |
|---|---:|---:|---:|---:|
| 1 fps fisso (produzione) | 669 | 3 | 5 | 0 |
| 3 fps, tutti | 2015 | 6 | 9 | 2 |
| miglior fotogramma per secondo (box × nitidezza locale) | 678* | 4 | 5 | 2 |
| miglior fotogramma per secondo (nitidezza globale, senza box) | 678 | 0 | 0 | 0 |

\* Il criterio col box richiede comunque il primo passaggio su tutti i fotogrammi: costa 3 volte
il detector. La nitidezza globale, che non costa nulla, sceglie peggio del campionamento fisso. Di
notte non cambia niente: 226-228 fotogrammi con candidati e mediana 0,699-0,700. **Spenta**.

**Keyframe** (`-skip_frame nokey`, uno ogni 4 s circa): mediana 0,693 contro 0,699 dei fotogrammi
qualunque, e col secondo passaggio 59 accettati su 65 candidati (91%, come gli altri). Non sono
migliori e sono 4 volte meno: **no**.

### ROI stretta (alternativa per il giorno)

Quadrante della strada, in alto a sinistra: 1920×1080 pixel nativi presi dal 4K, inviati al worker
in modalità dettaglio. Di giorno i candidati salgono da 5 a 13 e gli accettati da 0 a 3 (4 col
secondo passaggio). È utile come zona per telecamera, ma non sostituisce il secondo passaggio:
esclude per costruzione il resto della scena.

### Costo

Per fotogramma, sulla macchina di misura con il worker di produzione: decodifica JPEG 4K,
riduzione a 1920 e ricodifica 99 ms; primo passaggio (dettaglio) 164 ms; secondo passaggio
13 ms in media (239 chiamate su 669 fotogrammi, circa 36 ms a chiamata). In tutto circa +70% di
tempo per fotogramma, quasi tutto per la decodifica del 4K. Disco: nessun aumento, perché il
fotogramma salvato resta quello a 1920.

## Impostazioni consigliate

`plate_frame_prep.RECOMMENDED`:

```python
PrepOptions(second_pass=True, second_pass_below=0.8, second_pass_max_crops=4,
            margin_x=0.25, margin_y=0.5, crop_aspect=2.0, target_width=640, max_upscale=4.0)
# enhance='off', best_frame=False (default)
```

- `second_pass_below` = la soglia `confidence` della configurazione: si rianalizzano solo i
  candidati che oggi verrebbero scartati.
- FFmpeg **senza** `scale` (risoluzione nativa); il primo passaggio resta a 1920 tramite
  `split_frame`.
- Nessun cambiamento a confidenza, conferme o formato.

## Diff di aggancio proposto (NON applicato)

### `plate_backfill.py`: decodifica a risoluzione piena e secondo passaggio

Serve anche alla scansione SD (`plate_live_postprocess.py` usa `engine.decode` e `engine.record_frame`
di `Backfill`).

```diff
@@
 import ip_cameras
+import dataclasses
+import plate_frame_prep
 from stream_recordings import stop_process
 from video_engine import KillJob
 
 LOG=logging.getLogger('localcamhub.plate_backfill')
 ACTIVE={'queued','running','waiting','interrupted'}
 PROGRESS_POLL_SECONDS=5
+# Secondo passaggio sul ritaglio 4K: vedi docs/integration/plate-frame-prep.md.
+FRAME_PREP=plate_frame_prep.RECOMMENDED
+FRAME_LIMIT=8*1024**2 if FRAME_PREP.second_pass else 3*1024**2
@@
     async def decode(self,path):
         interval=self.recognition.config['interval']
-        self.decoder=await asyncio.create_subprocess_exec(str(self.base/'ffmpeg.exe'),...,'-vf',r'fps=1/'+str(interval)+r',scale=w=min(1920\,iw):h=-2','-threads','1','-c:v','mjpeg','-q:v','3',...)
+        scale='' if FRAME_PREP.second_pass else r',scale=w=min(1920\,iw):h=-2'
+        self.decoder=await asyncio.create_subprocess_exec(str(self.base/'ffmpeg.exe'),...,'-vf',r'fps=1/'+str(interval)+scale,'-threads','1','-c:v','mjpeg','-q:v','3',...)
@@
-                if len(buffer)>3*1024**2:raise ValueError('Fotogramma storico oltre limite.')
+                if len(buffer)>FRAME_LIMIT:raise ValueError('Fotogramma storico oltre limite.')
@@
+    async def ask_worker(self,jpeg):
+        """Secondo passaggio: solo immagine, senza roi ne' profilo dettagliato."""
+        self.process.stdin.write(json.dumps({'image':base64.b64encode(jpeg).decode()}).encode()+b'\n');await self.process.stdin.drain()
+        result=json.loads(await asyncio.wait_for(self.process.stdout.readline(),30))
+        if not isinstance(result,dict) or 'error' in result or not isinstance(result.get('items'),list) or len(result['items'])>32:raise ValueError('Risposta OCR storica non valida.')
+        return result['items']
+    async def refine(self,full,items):
+        """Sostituisce i candidati sotto soglia con la lettura sul ritaglio 4K, se migliore."""
+        options=dataclasses.replace(FRAME_PREP,second_pass_below=float(self.recognition.config['confidence']))
+        requests=await asyncio.to_thread(plate_frame_prep.second_pass_requests,full,items,options)
+        items=list(items)
+        for index,jpeg,mapping in requests:
+            items[index]=plate_frame_prep.merge_second_pass(items,index,await self.ask_worker(jpeg),mapping)
+        return items
@@ async def _process_file(self,ident,camera,event,path):
                 self.check_analysis_spec(name,frozen)
-                body={'image':base64.b64encode(image).decode(),'roi':list(frozen.roi)}
+                full=None
+                if FRAME_PREP.second_pass:image,full=await asyncio.to_thread(plate_frame_prep.split_frame,image)
+                body={'image':base64.b64encode(image).decode(),'roi':list(frozen.roi)}
@@
                 self.check_analysis_spec(name,frozen)
                 self.worker_metrics(result.get('metrics'))
+                if full is not None:result['items']=await self.refine(full,result.get('items',[]))
```

In `plate_live_postprocess.py`, nel ciclo che chiama `engine.decode(path)`, lo stesso schema:

```diff
                     body = {'image': base64.b64encode(image).decode(), 'roi': list(spec.roi)}
+                    full = None
+                    if plate_backfill.FRAME_PREP.second_pass:
+                        image, full = await asyncio.to_thread(plate_frame_prep.split_frame, image)
+                        body['image'] = base64.b64encode(image).decode()
@@
                     self.check(item, revision)
                     engine.check_analysis_spec(item['name'], spec)
+                    if full is not None:
+                        result['items'] = await engine.refine(full, result['items'])
```

Va ricalcolato `body['image']` dopo `split_frame`; il controllo `detector_calls == 5` riguarda
solo la risposta del primo passaggio, quindi resta valido.

### `plate_secondpass.py`: versione dell'analisi

I video già analizzati devono risultare "da rifare" col nuovo input. Va aggiunto al payload di
`parameters_hash`:

```diff
-        payload={'schema':1,'profile':self.profile,...,'confirmation_policy':'observe15-dedup60-v1'}
+        payload={'schema':1,'profile':self.profile,...,'confirmation_policy':'observe15-dedup60-v1','frame_prep':'crop-native-v1'}
```

Si può anche lasciarlo fuori quando `FRAME_PREP.second_pass` è spento, così le firme attuali
restano valide.

### `plate_recognition.py` (analisi live, oggi spenta su queste camere)

Stesso schema in `capture()` (togliere `scale` quando `FRAME_PREP.second_pass`, limite 8 MB) e in
`run()`. Dopo la risposta del worker: `split_frame` prima di comporre `body`, poi il secondo
passaggio con la stessa connessione `self.process`. A `record(..., image)` va passato il JPEG a
1920 restituito da `split_frame`, non il 4K: il limite di `save_snapshot` è 3 MB.

## Serve un modello diverso?

Per il caso misurato (targa ferma o lenta, ripresa da vicino) **no**: il secondo passaggio porta
la confidenza del detector sopra soglia senza toccare worker e modelli.

Per i veicoli in transito di giorno il limite è che il detector a 384 px **non trova** la targa
(5 candidati in 333 fotogrammi), e senza candidato il secondo passaggio non parte. Una ROI stretta
aiuta poco (da 5 a 13 candidati). Un detector con ingresso più grande (della stessa famiglia
yolo-v9 a 512/640 px, se disponibile) è il candidato da valutare a parte, con un download da
autorizzare. L'OCR `cct_xs_v2_global` non sembra il collo di bottiglia: 0,99 di media sui ritagli.

## Riproduzione

Gli script di misura e i fotogrammi stanno fuori dal repo, in `<work>\_plate_eval\prep\`. Non
contengono targhe nel repo e i risultati riportati qui sono solo aggregati. Test del modulo:
`python -W ignore -m unittest test_plate_frame_prep`.
