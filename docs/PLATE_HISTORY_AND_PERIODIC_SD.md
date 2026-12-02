# Storico targhe e recupero periodico microSD

In **Archivio eventi**, scegliere cartella, telecamere microSD, giorni e orari;
impostare i giorni iniziali (predefiniti: 7), attivare **Attiva la copia automatica**
e salvare. Il server copia una telecamera alla volta. Dopo il primo recupero usa
i cursori e scarica solo nuovi video. I filmati gia acquisiti e poi ruotati non
vengono riscaricati; cambiare i giorni non riavvolge i cursori delle camere note.

I nuovi video SD vengono analizzati per le targhe quando il riconoscimento e
abilitato su quella telecamera. Il pannello distingue i contatori microSD e
registrazione continua. La post-analisi dei nuovi segmenti continui con movimento
ha un consenso separato per canale in **Riconoscimento targhe** e richiede che
la registrazione sia gia attiva. Non avvia un nuovo recupero storico manuale.

Le quote SD e continua sono indipendenti. La rotazione rimuove i video piu vecchi
del relativo gruppo; ritaglio e fotogramma completo restano insieme alla lettura
fino alla scadenza dello storico configurata. Le immagini fanno parte della quota
SD e non vengono sacrificate per far posto a video. Una quota non liberabile puo
bloccare nuove acquisizioni. Il riconoscimento non garantisce targhe leggibili in
ogni filmato e mantiene soglie e conferme configurate.

In **Targhe riconosciute**, ogni lettura nuova ha il ritaglio e il fotogramma intero
dello stesso istante; cliccare l'immagine per ingrandirla. Le foto dell'ultimo
passaggio restano distinte dall'eventuale video conservato di un passaggio precedente.

Gli amministratori trovano **Elimina storico per data** nello stesso pannello:
scegliere la data finale inclusa (ora del server), calcolare il numero di letture,
confermare ed eliminare. L'azione riguarda tutte le telecamere, indipendentemente
dai filtri di ricerca, e rimuove letture e relative immagini. I video restano.
La cancellazione e definitiva, senza backup dello storico. Foto gia rimosse
in passato non possono essere ricostruite da questa funzione.


## Formato delle targhe accettate

In **Riconoscimento targhe**, il selettore **Formato targhe da accettare** offre
il controllo generico internazionale oppure **Auto italiane standard (AA123AA)**.
Quest'ultimo richiede due lettere, tre cifre e due lettere dell'alfabeto previsto;
non comprende moto, targhe storiche o estere. Non corregge automaticamente
caratteri incerti (salvo l'opzione esplicita `format_decode`, descritta sotto,
spenta di default) e un testo formalmente valido non dimostra che l'OCR sia esatto.

La policy vale per diretta, recupero SD e analisi dei video registrati, prima
delle conferme e del salvataggio delle immagini. Le configurazioni precedenti
restano internazionali finche non si sceglie esplicitamente l'altro formato.
I vecchi client che omettono il campo conservano la scelta gia attiva. Soglie,
ROI, conservazione, registrazione e quote rimangono indipendenti. Le correzioni
esplicitamente confermate dal proprietario restano nel file privato sul server;
non si assegnano targhe ai veicoli di cui non si conosce il testo corretto.


## Punteggio della lettura

Con un worker che manda `ocr_confidence` e `char_probs` (worker dal 2026-11) il
punteggio di una lettura e la sola confidenza OCR: la soglia `confidence` si
applica a quella e, in piu, il carattere piu debole (`min(char_probs)`) deve
arrivare a 0,9 (`MIN_CHAR_PROB`, calibrato sui video reali in
[PLATE_EVAL.md](PLATE_EVAL.md)). Il rilevatore resta solo un filtro, alla soglia
del worker (0,45 in `worker.json`): sulle targhe piccole di queste telecamere da
4K la sua confidenza resta fra 0,3 e 0,7 e, con il minimo usato prima, bloccava
ogni lettura. Senza quei campi (exe precedente) il punteggio resta il minimo fra
rilevatore e OCR, come prima. Il valore salvato in `confidence` e quello usato
per decidere. Contatori senza testo: `rejected_weak_character`,
`accepted_ocr_score` (con prefisso `historical_` per SD e postpass).

## Criterio di conferma: `decision`

Il file `plate_recognition.json` (e la POST amministrativa di `/api/plate-config`)
accetta `decision`, con tre valori. Il pannello non ha ancora un controllo: i
client che omettono il campo conservano la scelta attiva, come per il formato.

- `auto` (predefinito dal 2026-11-27): `consensus` per le letture con punteggio OCR,
  `exact` per un worker precedente, che quindi si comporta come prima. Sul banco
  reale, con il punteggio OCR, `exact` salva anche varianti di un carattere della
  targa di un veicolo fermo (5 spurie su 42 salvate), mentre il voto sulla traccia
  ne salva al piu una (misura reale: 37 corrette e 1 spuria, 35 delle 44 targhe
  presenti; con 3 conferme anche quella sparisce).
- `exact` (comportamento precedente): ogni fotogramma deve rispettare
  formato e soglia da solo; servono `confirmations` letture identiche su fotogrammi
  distinti entro 15 secondi. Il valore confrontato con la soglia e quello che il
  worker chiama `confidence`: il minimo tra la confidenza del rilevatore e la media
  delle probabilita per carattere dell'OCR. In fast-plate-ocr quella media comprende
  anche le posizioni di riempimento (9 posizioni per una targa di 7 caratteri), che
  di solito valgono quasi 1; nella pratica la soglia limita soprattutto il rilevatore.
- `consensus`: le letture dello stesso veicolo formano una traccia (stesso canale,
  quindi stessa camera e obiettivo; stessa lunghezza; al massimo un terzo dei
  caratteri diverso; centro del riquadro entro il 30% dell'immagine; meno di 15
  secondi dall'ultima lettura). Ogni fotogramma vota una sola volta per traccia,
  con le probabilita per carattere se il worker le manda (`alternatives` o
  `char_probs`), altrimenti con il punteggio del fotogramma ripetuto su ogni
  carattere (vecchio exe). Per ogni posizione vince il carattere con la massa media
  piu alta; la confidenza di consenso e quella della posizione piu debole dopo il
  voto, senza il rilevatore. Formato e soglia `confidence` si applicano al testo
  votato; servono almeno `confirmations` fotogrammi nella traccia. Se tutte le
  letture della traccia hanno il punteggio OCR, la posizione piu debole dopo il
  voto deve arrivare a `MIN_CHAR_PROB` (0,9) e la media delle confidenze OCR a
  `confidence`; il valore salvato e quella media. Anche le letture
  singole fuori formato o sotto soglia votano. Una traccia non produce mai una
  seconda targa diversa (`consensus_conflict`). Valgono la deduplica di 60 secondi,
  le impronte delle fonti, le immagini, le quote e le revoche dei postpass.

Cambiare `decision` o `format_decode` incrementa `config_revision` e revoca i
postpass in corso. Non cambia invece l'impronta dei video storici gia completati:
un video gia analizzato non viene rianalizzato solo per il nuovo criterio.
Cambiano invece l'impronta (`parameters_hash`, campo `engine` di `AnalysisSpec`)
i modelli del worker e la loro soglia (`ready.engine`), il contenuto di
`worker.json` e dei file dei modelli, la pipeline dei fotogrammi (nativa con
`image_hr` o ridotta a 1920) e la regola di punteggio del server. Un video
certificato da un altro motore viene rianalizzato dal successivo **Recupero
storico** (contatore `historical_engine_reanalysis`); i video mai certificati e
quelli analizzati da un exe precedente senza `engine` mantengono il salto
permanente di prima. Le letture gia salvate non si duplicano: valgono la deduplica
delle fonti e quella di 60 secondi.

## Risoluzione nativa: `image_hr`

Le telecamere registrano a 3840x2160. Un worker che nella riga `ready` dichiara
`capabilities.image_hr` riceve, per ogni fotogramma, il JPEG ridotto a 1920 px
(`image`, rilevatore e fotogramma salvato, limite 3 MB invariato) e il JPEG nativo
(`image_hr`, al massimo 8 MB): il worker legge dal nativo il ritaglio per OCR e
miniatura, con le coordinate del box riportate in scala, e lo decodifica solo se il
rilevatore ha trovato qualcosa. FFmpeg in quel caso non scala piu (limite del
fotogramma 8 MB) e il server riduce ogni fotogramma con
`plate_frame_prep.native_pair` (scalatura DCT del decoder JPEG). Vale per recupero
SD, analisi microSD periodica, post-elaborazione delle registrazioni e analisi in
diretta. Con un exe precedente resta tutto come prima. Il limite di riga verso il
worker sale a 16 MB, quello della pipe di risposta resta 24 MB.

## microSD: file piu lunghi del catalogo

FFmpeg decodifica tutti i fotogrammi del file, e sulle clip SD il file e spesso piu
lungo di 1-8 secondi rispetto all'intervallo del catalogo (oppure un fotogramma cade
esattamente sulla fine). Prima l'intero video andava in errore. Ora i fotogrammi oltre
la fine del catalogo, fino a 30 secondi, non vengono analizzati ne registrati
(contatore `frames_beyond_catalog` della post-elaborazione), il decoder arriva
comunque alla fine e il resto del video viene certificato. Oltre 30 secondi resta un
errore.
Le tracce restano in memoria (al massimo 32 per canale e 12 fotogrammi per
traccia) e si azzerano con il riavvio e con la cancellazione dello storico.

## Decodifica col formato: `format_decode`

`format_decode` (booleano, predefinito `false`) vale solo con `decision=consensus`
(o `auto` con un worker che manda il punteggio OCR)
e `plate_format=it_standard`, e solo se il worker manda `alternatives` (le prime
coppie carattere/probabilita per posizione). Quando il testo votato non rispetta
AA123AA o resta sotto soglia, sceglie per ogni posizione il carattere ammesso
(lettere `ABCDEFGHJKLMNPRSTVWXYZ` nelle posizioni 1, 2, 6, 7; cifre nelle altre)
con la massa piu alta. La confidenza diventa la probabilita del carattere scelto
condizionata al formato: massa del carattere diviso massa dei caratteri ammessi
piu la massa non elencata, trattata come ammessa per prudenza. La soglia resta la
stessa. Senza candidati ammessi in una posizione non si indovina nulla.

E l'unica eccezione alla regola "nessuna correzione automatica", e solo su scelta
esplicita: il testo OCR votato prima della decodifica e la sua confidenza restano
nella tabella `plate_decodings` e nel campo `format_decoded` della cronologia
(`ocr_text`, `ocr_confidence`, `policy`); il dettaglio lo segnala come lettura da
verificare sul ritaglio. `ocr_plate` continua a indicare il testo salvato, sul
quale lavorano correzioni confermate, ricerca e raggruppamento. Un testo decodificato
non prova l'identita del veicolo.

Contatori diagnostici, senza testo della targa: `consensus_observations`,
`consensus_waiting`, `consensus_same_frame`, `consensus_rejected_confidence`,
`consensus_rejected_format`, `consensus_conflict`, `consensus_disagreeing_frames`,
`invalid_alternatives`, `invalid_char_probs`, `format_decode_attempts`,
`format_decode_accepted`, `format_decode_changed`, `format_decode_rejected`,
`format_decode_unavailable`, `format_decoded_saved` (con prefisso `historical_`
per SD e postpass). Il riepilogo riporta anche `decision` e `format_decode`.


## Qualita delle registrazioni per il riconoscimento targhe

Nel pannello **Archivio e registrazione diretta**, la scelta **MKV · codec originale, minore uso della CPU** corrisponde a `live_format=mkv`. Salva il flusso video ricevuto senza una nuova ricodifica (`-c:v copy`): evita un ulteriore passaggio di compressione sul server e conserva risoluzione e codec del flusso selezionato. Non cambia le impostazioni della telecamera e non ricrea dettagli gia persi alla sorgente.

Il percorso **MP4 · H.264 compatibile con il browser**, gia usato in precedenza, ricodifica in H.264 con larghezza limitata a 1280 pixel, CRF25 e limite di bitrate di 2 Mbit/s. E adatto alla compatibilita browser, ma il file archiviato puo perdere dettaglio utile sulle targhe rispetto al flusso ricevuto.

L'anteprima browser di un MKV puo essere convertita separatamente in H.264 fino a 960 pixel/CRF25. Per confrontare il dettaglio conservato bisogna quindi distinguere il file archiviato originale dalla sua anteprima convertita. Cambiare formato riguarda le nuove registrazioni: non aumenta la qualita dei vecchi MP4 gia ricompressi.

MKV non garantisce una lettura OCR: contano anche il dettaglio gia presente nel flusso, la dimensione della targa nell'immagine, la messa a fuoco, il movimento e la luce. Il filtro del formato scarta testi non ammessi ma non migliora l'immagine e non prova l'esattezza di un testo. Le letture automatiche vanno sempre confrontate con il ritaglio e il fotogramma completo.


## Identita locale del server

Un browser nuovo o un client ancora privo di identita, aperto sul server stesso, riusa il profilo protetto del server gia inizializzato. Nome, permessi e vista restano quelli assegnati a quel profilo; il login obbligatorio del server continua a valere. Le identita gia conosciute e i PC remoti mantengono il normale riconoscimento tramite credenziale persistente. Nome del PC e intestazioni di indirizzo inoltrato non sono prove di identita. Un file identita del server non valido non autorizza la creazione di un sostituto.


## Filmati originali sulla microSD dopo la rotazione

Quando la quota elimina una copia SD dal server, lo storico mantiene il riferimento al filmato e l’orario reale del fotogramma di provenienza. Nel dettaglio appare **Video sulla microSD**: la ricerca avviene solo al clic, sulla stessa telecamera e lente, rispettando i permessi. Non certifica che il filmato sia ancora presente sulla scheda; un originale gia sovrascritto viene segnalato. Le nuove associazioni restano valide anche tra clip consecutivi e a cavallo della mezzanotte. Per le letture precedenti il collegamento viene ricostruito solo con una provenienza verificabile; negli altri casi resta **Cerca video su microSD** per orario. I riferimenti ai video vengono eliminati insieme alla relativa lettura quando si cancella o scade lo storico, senza backup. Le immagini conservate seguono la conservazione delle targhe e non la rotazione video.


## Fonti delle letture e riproduzione

La lista indica **Fonte ultima lettura**; nel dettaglio sono distinte **Origine lettura** e **Origine filmato**. MicroSD, Registrazione continua e Diretta (solo fotogramma) richiedono un riferimento verificabile: la semplice presenza di un video sovrapposto non dimostra la provenienza della lettura. I dati precedenti senza prova riportano **Fonte non disponibile**.

Le anteprime di file gia presenti sul server non aspettano il trasferimento delle microSD. Una sola conversione locale e un solo writer della cache operano alla volta; il file sorgente resta protetto dalla rotazione fino alla conclusione. La ricerca e lo scaricamento dalle telecamere conservano la normale serializzazione. Il lettore mostra subito la preparazione, scorre verso il video e segnala errori o la necessita di premere Play quando il browser impedisce l’avvio automatico.

## Analisi dei ritagli SD

Il dettaglio storico evita di spendere piu chiamate OCR sullo stesso identico ritaglio, lasciando spazio ad altri candidati nello stesso fotogramma; soglie e conferme restano invariate.
Le regressioni isolate verificano il risparmio di lavoro e la conservazione dei pixel, ma non dimostrano un aumento delle targhe riconosciute nei filmati reali.
