# Installazione di LocalCamHub

Questa e una repository privata di preparazione. Il proprietario ha autorizzato il backup GitHub privato; renderla pubblica richiede una nuova autorizzazione.

Il server richiede Windows e Python 3.12 o successivo. I client accedono dal browser, anche su altri sistemi. L'interfaccia e attualmente in italiano.

1. Creare e attivare un ambiente virtuale; installare con `python -m pip install -e .`.
2. Inizializzare con `localcamhub --data-dir data init --host <IP-LAN> --network <RETE-CIDR>`. Per prove esclusivamente sul server e disponibile `--host 127.0.0.1` senza subnet.
3. Installare separatamente MediaMTX Windows x64 in `data/mediamtx.exe`. La configurazione deriva dall'API v1.21.2; verificare prima di cambiare versione. Per conversione/eventi aggiungere FFmpeg e FFprobe con i rispettivi avvisi/licenze.
4. Verificare con `localcamhub --data-dir data check`, avviare con `localcamhub --data-dir data serve` e aprire l'URL mostrato.
5. Distribuire ai client solo il certificato pubblico `server.crt`, dopo verifica della provenienza. Non condividere chiave privata, registro accessi, codice amministratore o configurazioni delle camere.
6. Dal browser sul server configurare telecamere e utenti/PC. Per un amministratore remoto usare il codice monouso protetto `data/admin_setup.txt`, scegliendo personalmente nome utente e password. Non esiste una password predefinita.

I nuovi collegamenti sono da approvare per impostazione iniziale. L'amministratore puo scegliere la modalita automatica o richiedere il login. La copia automatica degli eventi e inizialmente spenta.

Rinominare il computer in Windows conserva identita e impostazioni, se si conservano lo stesso profilo utente/browser e i suoi dati. Nel pannello puo rimanere il nome precedente. Salva PC riapplica l'eventuale profilo di vista assegnato.

Il programma non apre porte del firewall, non installa servizi/avvii automatici e non disabilita controlli TLS. Per avvio permanente usare la gestione di processo prevista dal proprio ambiente. Per scaricare l'SDK usare i [collegamenti ufficiali nel README](../README.md#obtain-hcnetsdk-from-the-supplier). Download, installazione e utilizzo dipendono dall'accordo applicabile del fornitore: leggere e accettare le sue condizioni, senza considerare la licenza LocalCamHub un permesso sull'SDK.

La licenza del progetto e GPLv3 con il permesso aggiuntivo specifico in HCNetSDK-EXCEPTION.txt. Questo permesso mantiene gli obblighi sul sorgente LocalCamHub e non concede diritti sull'SDK: la verifica dei permessi del produttore resta necessaria prima della distribuzione. Vedere THIRD_PARTY.md.
