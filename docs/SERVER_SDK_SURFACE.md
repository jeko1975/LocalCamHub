# Superficie HCNetSDK usata dal server

Obiettivo del proprietario dal 2026-11-30: il "100%" è tutto ciò che il server usa davvero,
fatto dal codice nativo e verificato fisicamente su ogni modello (C6N, H8c, C90). Quando è
raggiunto, tutto passa al nativo in produzione e la DLL HCNetSDK si toglie. Il resto di
`docs/sdk-api-inventory.json` diventa facoltativo.

**Passaggio in produzione (2026-11-30).** Decisione del proprietario: "quando finiscono le
prove sulle H8c passa tutto in produzione". Dopo il commit di passaggio, nessuna via
predefinita del server carica la DLL.
- Tutti i gruppi del pannello sono nativi, su ogni obiettivo.
- Il download microSD del worker è nativo.
- Restano due vie di ritorno esplicite, tenute per qualche giorno:
  - `sd_recordings.WORKER_DOWNLOAD_SDK = True`, una costante di codice;
  - l'argomento Python privato `camera_control.run(..., _native_settings=False)`, usato solo
    dagli strumenti di confronto e mai raggiungibile da HTTP o dal worker
    (`test_native_write_gate.py`).
- La DLL resta nel pacchetto per qualche giorno; la sua rimozione è un secondo commit, dopo una
  settimana senza problemi.

**SDK ufficiale come scelta dell'amministratore (2026-12-02).** Decisione del proprietario: il
progetto usa la libreria nativa e mantiene la compatibilità con l'SDK Hikvision ufficiale,
configurabile ma non obbligatoria. `server.json` → `"hikvision_backend": "sdk"` (default
`"native"`, modulo `camera_backend`) porta impostazioni e download microSD sull'SDK installato
in `data/sdk/`; il server non parte se la DLL manca. La scelta la fa solo chi avvia il server
(variabile d'ambiente ereditata dal worker), mai una richiesta HTTP (`test_hikvision_backend.py`).
Con il default nessuna via carica la DLL, come sotto.

L'elenco qui sotto è ricavato dal **codice di produzione**, non dall'inventario. Si parte dagli
entrypoint (`localcamhub`, `video_server`, `client`, `avvia_vid`, `avvia_vid_update`,
`localcamhub_mcp`, `plate_worker`, `plate_worker_alt`), si seguono tutti gli `import`, compresi
quelli dentro le funzioni, e si guarda cosa ciascun percorso manda alla camera.
`test_server_sdk_surface.py` ricalcola l'elenco e fallisce se il codice cambia senza aggiornare
questo documento.

Le verifiche fisiche citate vengono da:
- `docs/coverage/physical_reads.json`: letture native confrontate con l'SDK sulla camera vera;
- `docs/native-physical-check-2026-11-27.json`, `...-27b.json` e `...-30-motion.json`: scritture
  native con rilettura SDK;
- `docs/native-session-lifetime-audit-2026-11-27.json` e `docs/pyezvizapi-physical-audit-2026-11-27.json`:
  sessione e microSD;
- le prove della sessione principale del 2026-11-30 (image sulla C90 obiettivo 2; download
  nativo contro SDK su C6N e C90), con esiti fuori dal repository.

Legenda:
- **Via**:
  - *nativo in produzione* = il default del server usa il codice nativo;
  - *solo ritorno indietro* = la DLL si carica solo con una delle due vie di ritorno;
  - *non usa né l'uno né l'altro* = la funzione passa da ONVIF, RTSP, WS-Discovery o SADP.
- **Banco**: confronto byte per byte con l'SDK sul banco loopback.
- **C6N/H8c/C90**: ✓ verificato, ✗ da verificare, = stesso errore dell'SDK (funzione non
  supportata dal modello), — non applicabile.

## 1. Chi carica la DLL

Nel codice di produzione l'unico modulo che carica `HCNetSDK.dll` è `sd_recordings_sdk`.
`sd_recordings` lo importa solo quando si accede esplicitamente ai nomi SDK.

Dopo il passaggio nessuna via predefinita lo raggiunge. Restano due chiamanti, entrambi solo
come ritorno indietro:
- `camera_control._settings_session` (`sd.session`), solo con `_native_settings=False`;
- il download microSD del worker, solo con `WORKER_DOWNLOAD_SDK = True`
  (`sd_recordings_sdk.download_raw`).

La ricerca della microSD è nativa (`native_recordings.list_events`), e lo era già prima.

Funzioni HCNetSDK citate dal codice di produzione: 19, tutte in `camera_control.py` e
`sd_recordings_sdk.py`.

| Funzione | Dove | Usata in produzione da | Equivalente nativo | Banco | C6N | H8c | C90 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| NET_DVR_Init | sd_recordings_sdk.library | solo ritorno indietro (sessione SDK del pannello, download SDK) | non serve (nessuna DLL) | sì | — | — | — |
| NET_DVR_SetSDKInitCfg | sd_recordings_sdk.library | idem | non serve | equivalente lato client | — | — | — |
| NET_DVR_SetConnectTime | sd_recordings_sdk.library | idem | timeout dei socket nativi | sì | — | — | — |
| NET_DVR_SetRecvTimeOut | sd_recordings_sdk.library | idem | timeout dei socket nativi | sì | — | — | — |
| NET_DVR_Cleanup | sd_recordings_sdk.session | idem | non serve | sì | — | — | — |
| NET_DVR_GetLastError | camera_control, sd_recordings_sdk | idem | eccezioni con codice SDK (`camera_native_errors`) | sì | — | — | — |
| NET_DVR_Login_V40 | sd_recordings_sdk.session, download_raw | idem | `camera_native.Session.login` (impostazioni, autoconfigurazione), `SessionV2` (microSD) | sì | ✓ | ✓ | ✓ |
| NET_DVR_Logout | sd_recordings_sdk.session | idem | `Session.close` | sì | ✓ | ✓ | ✓ |
| NET_DVR_GetDVRConfig | camera_control.read_blob | solo ritorno indietro (`_native_settings=False`) | `camera_native_settings.Settings.read` / `read_blob` | sì | ✓ | ✓ | ✓ |
| NET_DVR_SetDVRConfig | camera_control.save_group | solo ritorno indietro | `Settings.write_blob` (apply per gruppo) | sì | vedi §2 | vedi §2 | vedi §2 |
| NET_DVR_GetDeviceAbility | camera_control.ability | solo ritorno indietro | `camera_native_ability.ability` | sì | ✓ | ✓ | ✓ |
| NET_DVR_FindFile_V30 | sd_recordings_sdk.list_events | nessuno (solo strumenti di confronto) | ricerca 0x111040 di `camera_native` (nativo in produzione) | sì | ✓ | ✓ | ✓ |
| NET_DVR_FindNextFile_V30 | idem | nessuno | idem | sì | ✓ | ✓ (2026-11-30, 9 voci uguali) | ✓ |
| NET_DVR_FindClose_V30 | idem | nessuno | idem | sì | ✓ | ✓ (2026-11-30) | ✓ |
| NET_DVR_GetFileByTime_V40 | sd_recordings_sdk.download_raw | solo ritorno indietro (`WORKER_DOWNLOAD_SDK = True`) | OPEN 0x30102 di `camera_native.Session.download` | sì | ✓ | ✓ (3 clip su 4; vedi §4) | ✓ |
| NET_DVR_GetFileByName | sd_recordings_sdk.download (nome) | nessuno | OPEN 0x30101, non usata dal server | sì | — | — | — |
| NET_DVR_PlayBackControl_V40 | sd_recordings_sdk.download_raw | solo ritorno indietro | START 0x30103 e keepalive 0x30109 nel download nativo | sì | ✓ | ✓ (3 clip su 4; vedi §4) | ✓ |
| NET_DVR_GetDownloadPos | sd_recordings_sdk.download_raw | solo ritorno indietro | avanzamento contato dal download nativo | sì | ✓ | ✓ (3 clip su 4; vedi §4) | ✓ |
| NET_DVR_StopGetFile | sd_recordings_sdk.download_raw | solo ritorno indietro | chiusura della connessione di download | sì | ✓ | ✓ (3 clip su 4; vedi §4) | ✓ |

## 2. Impostazioni del pannello (`camera_control`, via decisa da `settings_path`)

Tutti i gruppi sono **nativi in produzione** su ogni obiettivo (`NATIVE_DEFAULT_GROUPS =
frozenset(GROUPS)`). La protezione osd/motion (`RELREC_CLEARED_BY_SET1003`, conferma
`relrec_loss_confirmation_required` per la C6N 1Q5WFL, confronto dei byte dopo il SET) vale
sulla via nativa come su quella SDK.

| Gruppo | GET / SET | Via in produzione | Banco | Lettura nativa C6N/H8c/C90 | Scrittura nativa C6N/H8c/C90 |
| --- | --- | --- | --- | --- | --- |
| image, obiettivo 1 | 1067 / 1068 | nativo in produzione | sì | ✓ / ✓ / ✓ | ✓ / ✓ / ✓ |
| image, obiettivo ≥2 | 1067 / 1068 | nativo in produzione: canale BE16 ai byte 30:32 della testata, come l'SDK | sì (2026-11-30, canali 1, 2, 3, 4, 13, 33) | — / — / ✓ (obiettivo 2, prova a vuoto 2026-11-30: vista uguale all'SDK, ripristino esatto) | — / — / ✓ (obiettivo 2, 2026-11-30: brightness +1 e ripristino nativo) |
| osd | 1002 / 1003 | nativo in produzione | sì | ✓ / ✓ / ✓ | ✓ / ✓ / ✓ |
| motion | 1002 / 1003 | nativo in produzione | sì | ✓ / ✓ / ✓ | ✓ (C6N 8H8WFL, 2026-11-30) / ✓ / = (gruppo non disponibile su entrambe le vie) |
| encoding | 1040 / 1041 | nativo in produzione | sì | ✓ / ✓ / ✓ | ✓ / ✓ / ✓ (obiettivi 1 e 2) |
| speaker (volume) | 3237 / 3238 | nativo in produzione | sì | ✓ / ✓ / ✓ | ✓ / ✓ / ✓ |
| recording | 1004 / 1005 | nativo in produzione | sì: serializzatore, ACK e percorso del server (2026-11-30, canali 1 e 2). Due differenze volute: i byte riservati vengono ripassati dal filo e il tipo 6 è inviato come 9 | ✓ / ✓ / = (GET1004 non risponde neanche all'SDK) | ✓ / ✓ / — |
| capacità (tipi 9, 8, 14) | GetDeviceAbility | nativo in produzione | sì | ✓ / ✓ / ✓ | — |
| login e logout di controllo | 0x10000 / 0x10100 | nativo in produzione | sì | ✓ / ✓ / ✓ | — |

Le scritture native sono state provate sul primo obiettivo, una camera per modello e un campo
per gruppo; sul secondo obiettivo, encoding e image sulla C90
(`native-physical-check-2026-11-30-image-lens2.json`). Vedi `not_verified` in
`native-physical-check-2026-11-27.json`.

## 3. Altre funzioni del server

| Funzione | Codice | Protocollo verso la camera | Via | Banco | C6N | H8c | C90 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Ricerca microSD | `native_recordings.list_events` → `camera_native` | login `SessionV2`, ora 0x20500, ricerca 0x111040 | nativo in produzione | sì | ✓ | ✓ | ✓ |
| Download microSD | `recording_routes` → `sd_recordings.download` → worker → `native_recordings.download_raw` | OPEN 0x30102 con la finestra dell'SDK (`REQUEST_END_AS_SDK`), START 0x30103, keepalive 0x30109; seconda testata come l'SDK (`SD_SECOND_HEADER_CONTINUES`) | **nativo in produzione** (`WORKER_DOWNLOAD_SDK = False`) | sì (`tools/sd_download_bench.py`) | ✓ (byte identici all'SDK) | ✓ 3 clip su 4 identiche; la quarta è più lunga dell'SDK (vedi §4) | ✓ (byte identici all'SDK) |
| Durata della sessione `SessionV2` | `camera_native_session_v2` | parola di autenticazione temporizzata | nativo in produzione | sì | ✓ (300 s) | ✓ (download) | ✓ (300 s) |
| Aggiunta guidata (sonda nativa) | `camera_autoconfig.native_probe` | login, GET_DEVICECFG_V40 0x1110c2, GET_HDCFG_V40 0x111050, abilità tipo 1, STDXML `services` | nativo in produzione | sì | ✓ | ✓ | ✓ |
| PTZ (movimento, stop, preset, info) | `camera_control.run` → `camera_onvif.Onvif` | ONVIF | non usa né l'uno né l'altro | — | — | — | — |
| Istantanea JPEG | `camera_snapshot.capture`, `camera_autoconfig` | ONVIF / ffmpeg su RTSP | non usa né l'uno né l'altro | — | — | — | — |
| Live, registrazione continua, audio | `video_engine`, `camera_feeds`, `stream_recordings` | RTSP (MediaMTX, ffmpeg) | non usa né l'uno né l'altro | — | — | — | — |
| Movimento e notifiche | `motion_recording`, `push_*` | analisi locale dei segmenti, nessun evento della camera | non usa né l'uno né l'altro | — | — | — | — |
| Ricerca delle camere in rete | `camera_discovery` | WS-Discovery e SADP (UDP 37020) | non usa né l'uno né l'altro | — | — | — | — |
| Wi-Fi, NTP, rete, PTZ privato, diagnostica estesa | `camera_native_wifi`, `camera_native_network`, `camera_native_ptz`, `camera_native_diagnostics` | — | importati, ma nessun percorso del server li chiama, salvo `device_info`, `disks` e `capabilities('basic')` della sonda | — | — | — | — |

Nessun talk, allarme, evento della camera o cattura JPEG del protocollo privato passa dal server.

## 3 bis. Bit della risposta di login che cambiano le chiamate del server

Prova del 2026-11-30, `tools/server_login_gates_capture.py` e `test_server_login_gates.py`: sul
banco si accende un bit alla volta della seconda risposta di login (byte 4..251) e si eseguono
le 22 chiamate SDK del server. Le C6N, H8c e C90 dell'impianto hanno spenti tutti i bit
trovati, quindi le prove fisiche non cambiano; un modello diverso potrebbe averli accesi.
- **Byte 65 bit 3:** GET1067/SET1068 (image) col canale BE32 in coda. La GET è da 36 byte; la
  SET ha il canale BE32 seguito dai primi 148 byte del corpo. Il nativo manda la stessa forma
  (`camera_native_ccdparamcfg.IMAGE_LOGIN_GATE`), confrontata con l'SDK su 72 casi: canali 1,
  2, 3, 4, 13 e 33, sei strutture, bit acceso e spento (`test_native_image_channel_tail.py`).
- **Byte 64 bit 4:** GET_HDCFG_V40 diventa 0x116119, con il canale anche in coda. L'SDK accetta
  la stessa risposta da 4760 byte e restituisce la stessa struttura. `Diagnostics.disks` manda
  la stessa forma (`disks_request`, `test_native_disks_login_form.py`).
- **Byte 79 bit 0:** STDXML services, l'SDK rifiuta in locale con 23; il nativo fa lo stesso
  (`STDXML_LOGIN_GATE`).
- **Byte 63 e byte 64:** l'SDK li copia nella struttura di GET_DEVICECFG_V40, ma
  `device_info` non usa quei campi.
- **Byte 73 bit 6:** fa solo rifiutare il login (errore 154).

Nessun altro bit cambia il resto del pannello, le capacità, la ricerca o il download microSD.

## 4. Cosa manca

1. **Prove sulle H8c (2026-11-30)**, fatte dalla sessione principale in sola lettura:
   - ricerca microSD su una H8c: `FindFile_V30` e `_V40` uguali all'SDK, 9 voci native e 9 SDK
     uguali in nome, inizio, fine, dimensione, blocco e scheda (V40 anche tipo di flusso).
     Quindi `FindNextFile_V30` e `FindClose_V30` sono verificate;
   - le 4 clip che restavano incomplete: 3 sono identiche byte per byte all'SDK (16.410.120,
     15.124.496 e 18.494.696 B);
   - **la quarta (3 s) era diversa**: l'SDK scrive 1.124.712 B, il nativo 3.959.000 B, con i
     primi 1.124.712 B identici. Causa, misurata sul banco (`tools/sd_download_bench.py`,
     `test_sd_download_bench.OpenWindow`): la finestra della OPEN 0x30102. L'SDK chiede
     esattamente l'ora di fine dell'evento; il nativo chiedeva fine + min(5 s, native_end − fine),
     un margine del 24/10 contro i firmware che arrotondano la fine a un fotogramma chiave. Con
     la seconda testata ormai accettata, il nativo seguiva il flusso nel file SD successivo.
     L'SDK chiude solo sul blocco 21 e non legge i tempi del flusso.
     **Correzione** (decisione del proprietario del 2026-11-30, "Toglilo come l'SDK"):
     `native_recordings.REQUEST_END_AS_SDK = True`, la richiesta finisce all'ora di fine
     dell'evento come l'SDK; con `False` torna il margine. Il controllo di `native_end` resta.
   - **Durata:** la mattina del 2026-11-30, con l'SDK in produzione e quindi senza margine, 10
     download H8c su 236 sono stati rifiutati come `duration_short`, con 2-3 s in meno
     dell'intervallo. Il proprietario ha deciso di "rilassare il controllo della durata di
     qualche secondo" (main 3ada79e): `sd_recordings.DURATION_TOLERANCE_S = 4`, prima era
     durata − 2. Va in produzione insieme a `REQUEST_END_AS_SDK`.
2. **Una settimana senza problemi**, poi un secondo commit che toglie la DLL dal pacchetto,
   insieme alle due vie di ritorno.
3. Resta da provare, senza bloccare il passaggio: la scrittura sul secondo obiettivo per gli
   altri gruppi (osd, motion, speaker, recording).

Fuori dal nuovo 100%, perché il server non li usa: tutte le altre voci di
`docs/sdk-api-inventory.json`, compresi i difetti trovati dalla prova fisica del 2026-11-28
(GET_SECURITYMODE, GET_ALARMSOUNDMODE, GET_DEVICECFG_V50, stato 14 dei CAP cloud,
FindDVRLog), che restano lavoro facoltativo.
