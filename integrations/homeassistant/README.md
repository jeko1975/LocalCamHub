# LocalCamHub per Home Assistant

Integrazione custom che collega Home Assistant a un gateway LocalCamHub **in LAN**, con un
token API v1 limitato per scope e camera e il certificato del gateway fissato (impronta
SHA-256 o PEM). La verifica TLS non si può disattivare.

- Camere con diretta **WebRTC nativa** tramite il gateway e istantanee.
- Movimento in push (flusso eventi SSE o webhook firmato HMAC).
- Targhe riconosciute come entità `event` ed evento `localcamhub_plate`: **dato personale**,
  attive solo su richiesta.
- Sensori dell'archivio e del motore video, servizi PTZ (solo con lo scope `ptz`).

Richiede Home Assistant 2026.10 o successivo. Con la 2026.11, le camere esposte ad Alexa
tramite Home Assistant Cloud funzionano su Echo Show in WebRTC.

Installazione manuale: copiare `custom_components/localcamhub` in
`config/custom_components/` e riavviare Home Assistant, poi *Impostazioni → Dispositivi e
servizi → Aggiungi integrazione → LocalCamHub*.

Documentazione completa, con scelte, limiti, Alexa/Google e privacy:
[`docs/SMART_HOME.md`](../../docs/SMART_HOME.md) nel repository LocalCamHub.

Test (venv separato con `requirements_test.txt`): `python run_tests.py -q`.

Licenza: GPL-3.0-only con l'eccezione HCNetSDK di LocalCamHub
(`LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception`). L'integrazione non
usa l'HCNetSDK.
