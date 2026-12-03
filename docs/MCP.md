# Server MCP di LocalCamHub

`localcamhub_mcp.py` è un server [MCP](https://modelcontextprotocol.io) (Model Context Protocol): permette a un assistente AI come Claude Desktop o Claude Code di consultare il gateway LocalCamHub (elenco telecamere, stato, istantanee, eventi, targhe, registrazioni, diagnostica, impostazioni in sola lettura) e, solo se il token lo consente, di muovere le telecamere PTZ.

Il server MCP gira sul PC dove gira l'assistente, non sul server LocalCamHub. Parla **solo** con l'API di integrazione `https://<server>:9443/api/v1`, con un token bearer e la verifica TLS sempre attiva; non legge mai i file del server e non riceve mai le credenziali delle telecamere.

## Installazione

Serve Python 3.12 o successivo. L'SDK MCP è un extra opzionale:

```
pip install "localcamhub[mcp]"
```

oppure, per un’installazione con il solo file, copia [il modulo MCP](../localcamhub_app/client/localcamhub_mcp.py) e installa le dipendenze:

```
pip install mcp aiohttp
```

Sono supportati sia `mcp` 2.x (`MCPServer`) sia `mcp` 1.x (`FastMCP`). Se l'SDK manca, l'avvio si ferma con il comando da eseguire.

## 1. Creare il token

Nella pagina di LocalCamHub, da amministratore, apri **Funzioni > Integrazioni** (il pulsante accanto a *Utenti e PC*) e nella scheda *Token* crea un token per l'assistente:

- dagli un nome riconoscibile (per esempio `claude-desktop-ufficio`) e una scadenza;
- scegli **solo gli scope necessari**. Per consultare telecamere ed eventi bastano `cameras:read`, `snapshot` ed `events:read`; aggiungi `plates:read`, `recordings:read`, `diagnostics:read`, `settings:read` solo se servono. Concedi `ptz` solo se vuoi davvero che l'AI possa **muovere fisicamente** le telecamere;
- scegli l'**utente** di cui il token eredita i permessi: il token vale solo per le telecamere e le funzioni permesse a quell'utente (le targhe richiedono anche *Targhe riconosciute* abilitate sull'utente).

Il token (`lch_...`) si vede una sola volta: salvalo subito in un file di testo dedicato, per esempio `%APPDATA%\LocalCamHub\mcp-token.txt`, con una sola riga che contiene il token. Proteggi il file in modo che lo legga solo il tuo utente, per esempio da un prompt dei comandi:

```
icacls "%APPDATA%\LocalCamHub\mcp-token.txt" /inheritance:r /grant:r "%USERNAME%:R"
```

Il comando toglie i permessi ereditati da quel solo file e lascia la lettura al tuo utente. Se il token finisce dove non deve, revocalo dal pannello.

## 2. Copiare il certificato del server

Il gateway usa un certificato autofirmato (`server.crt`, nella cartella dati del server) che contiene l'IP LAN del server. Copia **solo** `server.crt` (mai `server.key`) sul PC dell'assistente, per esempio in `%APPDATA%\LocalCamHub\server.crt`, e indica quel file in `LOCALCAMHUB_CA_FILE`.

Usa come indirizzo esattamente l'IP scritto nel certificato (per esempio `https://192.168.1.10:9443`): se l'indirizzo non corrisponde, o il certificato è un altro, la connessione viene rifiutata. La verifica TLS non si può disattivare. Se il certificato del server viene rigenerato, ricopialo.

## 3. Configurazione

Variabili d'ambiente (o argomenti equivalenti):

| Variabile | Argomento | Significato |
|---|---|---|
| `LOCALCAMHUB_URL` | `--url` | Origine del gateway, solo `https://host:porta`, senza percorso né credenziali. |
| `LOCALCAMHUB_TOKEN_FILE` | `--token-file` | File con il token (consigliato). |
| `LOCALCAMHUB_TOKEN` | — | Token direttamente nella variabile; usato solo se manca il file. |
| `LOCALCAMHUB_CA_FILE` | `--ca-file` | `server.crt` del gateway. Senza, vale l'archivio certificati di sistema. |
| — | `--http`, `--port` | Trasporto streamable HTTP su `127.0.0.1` (porta predefinita 8765) invece di stdio. |
| — | `--timeout`, `-v` | Timeout delle chiamate API in secondi (predefinito 20); log più dettagliati su stderr. |

I percorsi accettano variabili come `%APPDATA%` e `~`. Il token **non** si passa mai sulla riga di comando (sarebbe visibile nella lista processi): se ci prova, il server si rifiuta di partire. Il token non viene mai scritto nei log né restituito dai tool.

All'avvio il server chiama `GET /api/v1/token` e registra solo i tool permessi dagli scope del token. Se la chiamata fallisce (server spento, token revocato...), registra i soli tool di lettura, che risponderanno con un errore chiaro, e nessun tool PTZ.

### Claude Desktop

In `claude_desktop_config.json` (menu Impostazioni > Sviluppatore > Modifica configurazione):

```json
{
  "mcpServers": {
    "localcamhub": {
      "command": "python",
      "args": ["-m", "localcamhub_mcp"],
      "env": {
        "LOCALCAMHUB_URL": "https://192.168.1.10:9443",
        "LOCALCAMHUB_TOKEN_FILE": "%APPDATA%\\LocalCamHub\\mcp-token.txt",
        "LOCALCAMHUB_CA_FILE": "%APPDATA%\\LocalCamHub\\server.crt"
      }
    }
  }
}
```

Se il modulo non è installato con pip, usa il percorso del file, per esempio `"args": ["D:\\LocalCamHub\\localcamhub_mcp.py"]`, e come `command` il Python in cui hai installato `mcp`. Questo percorso può puntare al launcher del checkout completo o a una copia del modulo indicato sopra. Riavvia Claude Desktop dopo la modifica.

### Claude Code

Da riga di comando (registra il server per il tuo utente):

```
claude mcp add --transport stdio --scope user --env LOCALCAMHUB_URL=https://192.168.1.10:9443 --env "LOCALCAMHUB_TOKEN_FILE=%APPDATA%\LocalCamHub\mcp-token.txt" --env "LOCALCAMHUB_CA_FILE=%APPDATA%\LocalCamHub\server.crt" localcamhub -- python -m localcamhub_mcp
```

Le opzioni vanno prima del nome del server; quello che segue `--` è il comando da avviare. Il server espande da sé `%APPDATA%`, quindi il valore può restare letterale.

Oppure in un `.mcp.json` di progetto, che non contiene segreti e può essere condiviso:

```json
{
  "mcpServers": {
    "localcamhub": {
      "command": "python",
      "args": ["-m", "localcamhub_mcp"],
      "env": {
        "LOCALCAMHUB_URL": "https://192.168.1.10:9443",
        "LOCALCAMHUB_TOKEN_FILE": "%APPDATA%\\LocalCamHub\\mcp-token.txt",
        "LOCALCAMHUB_CA_FILE": "%APPDATA%\\LocalCamHub\\server.crt"
      }
    }
  }
}
```

Non mettere mai il token in `claude_desktop_config.json`, `.mcp.json` o in un repository: usa sempre `LOCALCAMHUB_TOKEN_FILE`.

## Tool disponibili

| Tool | Scope richiesto | Tipo | Cosa fa |
|---|---|---|---|
| `list_cameras` | `cameras:read` | lettura | Elenco telecamere con id, modello, canali pronti, capacità e permessi del token. |
| `camera_status` | `cameras:read` | lettura | Stato del gateway; con `camera`, anche il dettaglio di quella telecamera. |
| `get_snapshot` | `snapshot` | lettura | Istantanea attuale di un obiettivo, restituita come immagine JPEG. |
| `recent_events` | `events:read` (+ `plates:read` per le targhe) | lettura | Eventi di movimento e targa; predefinito ultime 24 ore, massimo 7 giorni. |
| `search_plate` | `plates:read` | lettura | Ricerca anche parziale nello storico targhe; predefinito ultimi 7 giorni, massimo 31. |
| `get_plate_image` | `plates:read` | lettura | Immagine JPEG salvata con una lettura targa trovata da `search_plate`. |
| `list_clips` | `recordings:read` | lettura | Elenco delle registrazioni in un intervallo (massimo 7 giorni) con il percorso API di download. Le clip non vengono scaricate. |
| `diagnostics` | `diagnostics:read` | lettura | Diagnostica del gateway, senza segreti. |
| `camera_settings` | `settings:read` | lettura | Impostazioni attuali della telecamera, in sola lettura: non cambia nulla. |
| `ptz_info` | `ptz` | lettura | Capacità PTZ e preset di un obiettivo. |
| `ptz_control` | `ptz` | **distruttivo** | **Muove fisicamente la telecamera**: `move` (direzione, velocità 0,1-1, durata 0,1-0,5 s), `stop`, `preset`, `home`. |

`search_plate` e `get_plate_image` non vengono registrati se il riconoscimento targhe è disattivato sul server. Con lo scope `cameras:read` è disponibile anche la risorsa `localcamhub://cameras` (JSON dell'elenco telecamere).

I tool di lettura sono marcati `readOnlyHint=true, destructiveHint=false`; `ptz_control` è marcato `readOnlyHint=false, destructiveHint=true`, così i client MCP chiedono conferma prima di usarlo.

## Avvertenze

- **PTZ**: `ptz_control` sposta davvero la telecamera e può lasciarla puntata altrove (per esempio fuori da una zona di riconoscimento targhe). Concedi lo scope `ptz` solo a token che ne hanno bisogno e non approvare automaticamente quel tool nel client.
- **TLS**: la verifica del certificato e del nome host è sempre attiva e non esiste un'opzione per disattivarla. Sono accettati solo URL `https://`, senza credenziali o percorsi; i redirect non vengono seguiti.
- **Trasporto HTTP**: con `--http` il server ascolta solo su `http://127.0.0.1:<porta>/mcp`, in chiaro e **senza autenticazione propria**: qualunque programma o utente di questo PC può usarlo con i permessi del token. Preferisci stdio; usa `--http` solo su un PC personale.
- **Dati in uscita**: le risposte sono limitate (JSON 4 MiB, JPEG 6 MiB) e ripulite da chiavi come password, secret, token e da credenziali dentro gli URL, anche se l'API già non le fornisce.
- **Errori**: gli errori dell'API (401 token non valido o scaduto, 403 scope mancante, 429 troppe richieste con il tempo di attesa, 404, 501, 503) vengono restituiti all'assistente come messaggi chiari, senza il token.
