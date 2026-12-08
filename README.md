# LocalCamHub

<img src="assets/brand/localcamhub-logo.png" alt="LocalCamHub logo" width="420">

Manage IP cameras and browser webcams on a private local network.

[Project icon](assets/brand/localcamhub-icon.png)

**Public pre-release.** Code license: **GPLv3 only with a specific HCNetSDK additional permission**; read [LICENSE](LICENSE) and [HCNetSDK-EXCEPTION.txt](HCNetSDK-EXCEPTION.txt) together. By default LocalCamHub uses the open [IrisOpenVideoLib](https://github.com/jeko1975/IrisOpenVideoLib) camera protocols and needs no vendor SDK. The official Hikvision HCNetSDK stays supported as an optional backend: it is never bundled, and each administrator who wants it downloads it from the supplier under the supplier's own terms (see [Hikvision backend](#hikvision-backend-native-or-official-sdk) and [THIRD_PARTY.md](THIRD_PARTY.md)).

The camera code is growing into **IrisOpenVideoLib**, an open multi-brand camera library (Apache-2.0) of which Hikvision/EZVIZ is the first driver. It is published on its own at [github.com/jeko1975/IrisOpenVideoLib](https://github.com/jeko1975/IrisOpenVideoLib); see also [iris/README.md](iris/README.md) and [docs/LIBRARY_ARCHITECTURE.md](docs/LIBRARY_ARCHITECTURE.md). Until the migration described there is done, LocalCamHub keeps its own copy of the modules in [`localcamhub_app/cameras/hikvision/`](localcamhub_app/cameras/hikvision/).

The interface currently uses Italian labels. The server targets **Windows**, Python 3.12 or newer. Clients use a current browser on Windows, macOS or Linux. Other server operating systems and cameras not yet tested are not claimed as supported.

## Features

### Live cameras, webcams and personal panels

- Watch IP cameras and browser-published PC webcams over WebRTC on the LAN. Switch between the full wall, IP cameras, Meet webcams and a personal panel. A browser can join as a viewer or publish its webcam. Webcam microphones start muted and require both server consent and an explicit action on the client.
- Build named camera groups, drag tiles to reorder them or move them between groups, and choose 1×, 2× or 4× tile sizes. Save named view profiles and assign them to workstations. Each recipient sees the cameras they have permission to view.

### Camera enrollment and device controls

- Find cameras on the LAN with ONVIF WS-Discovery or SADP, with optional TCP checks. Add a camera using its local account, scan its label QR from a photo in the browser, or enter its connection details manually. Review the proposed configuration before saving. [Camera enrollment](docs/CAMERA_ENROLLMENT.it.md)
- Select individual lenses on supported multi-lens cameras. Use ONVIF pan, tilt, zoom, preset positions and home position as the device supports them. Movement steps stop automatically. Different permissions control movement and internal settings. [See the controls](#ptz-and-per-lens-camera-controls)
- Read and change supported Hikvision/EZVIZ image, OSD, motion, encoding, speaker volume and microSD recording settings. The native Iris backend is the default, with the separately installed HCNetSDK as an option. Tapo and generic devices can use compatible ONVIF and RTSP functions. Tapo support has been checked with synthetic tests. [Hikvision/EZVIZ capabilities](docs/SERVER_SDK_SURFACE.md) · [Tapo support](docs/TAPO_SUPPORT.md)

### Events, recording and recovery

- Search, play and download clips from the server archive or a compatible camera’s microSD. Schedule new microSD copies by camera, day and time, with an initial catch-up period. Manual historical recovery proceeds by calendar day and resumes from per-camera progress. [Calendar-day recovery](docs/DAY_FIRST_RECOVERY.md)
- Record selected RTSP channels as video-only segments in MP4 with H.264 conversion or MKV with the original codec. Optional motion optimization can discard new static segments while keeping neighboring intervals and known license plate events. [Motion-optimized recording](docs/MOTION_RECORDING.md)
- Set independent storage quotas for continuous recordings and microSD copies. Rotation removes the oldest eligible videos managed by LocalCamHub. The archive panel also exposes storage diagnostics and configurable gateway and video-engine ports.

### Local license plate recognition

- Enable optional CPU recognition per IP channel. Set the area of interest, accepted plate format, confidence and confirmations. The worker uses locally supplied models. Recognition can run on live frames and newly copied microSD clips, with optional post-processing of new continuous recordings with motion. Channels can use existing videos or dedicated server recording. [Recognition settings and sources](docs/PLATE_HISTORY_AND_PERIODIC_SD.md)
- Search by full or partial plate text, date and camera. Open a plate to see its grouped passages, recognition confidence, cropped plate, complete frame and linked clip. Playback can seek near the reading time. When the archived copy is unavailable, the history can look for the original on the same camera and lens where microSD access is supported. [Grouped history](docs/GROUPED_PLATES.md) · [Plate search](docs/PLATE_SEARCH.md)
- Apply owner-confirmed corrections through the protected server configuration while preserving the original OCR reading. The history flags inferred associations for human review and groups multiple readings from the same archived file. Access to plate history is opt-in and limited to cameras with effective recording permission. Reading and image retention is configurable.

### Users, workstations and desktop client

- Approve and manage workstations with persistent identities. Assign named permission and view profiles, set camera rights for live video, recordings, movement and configuration, and merge duplicate workstation records. When both user and workstation rules apply, access is limited to the intersection. The Meet shortcut can limit webcam access to the user’s own camera while keeping IP-camera permissions.
- Distribute the optional Windows desktop app as a per-user MSI or ZIP with the gateway URL, public certificate and integrity manifest. It supports verified updates, Startup and persistent workstation enrollment. The gateway also supports a custom application name and icon and refreshes the web interface after an update. [Windows installers](docs/CLIENT_INSTALLERS.md) · [Desktop recovery](docs/DESKTOP_RECOVERY.md)

### Phone notifications and integrations

- Enable Web Push per user and device on supported Android browsers and iOS/iPadOS Home Screen web apps. Rules cover motion, plate watchlists, camera availability, archive errors and low disk space, with schedule and quiet-hour controls. Plate text and previews are off by default. [Phone notifications](docs/PUSH_NOTIFICATIONS.md)
- Use scoped, expiring HTTPS API tokens for camera status, snapshots, receive-only WebRTC, events, plate search, recordings, diagnostics, read-only settings and authorized PTZ. The API offers Server-Sent Events, signed outbound webhooks and OpenAPI. An optional MCP server lets assistants use the same scoped API. The Home Assistant integration exposes local camera, motion and diagnostic entities with optional plate and PTZ access. [API v1](docs/API.md) · [MCP](docs/MCP.md) · [Home Assistant](integrations/homeassistant/README.md)

## Screenshots

These screenshots come from a local demo of the application. Camera views and
clips use AI-generated scenes. The local OCR worker read the fictional plate
text in generated vehicle images. Devices, accounts, events and camera replies
are demonstration data.

### Live camera wall and personal panels

![LocalCamHub live camera wall with four demo camera feeds](docs/screenshots/live-dashboard.webp)

<details>
<summary>Webcam Meet, personal panels and saved view profiles</summary>

![Webcam Meet view with two simulated workstations and audio muted](docs/screenshots/webcam-meet.webp)

![Personal panel with named camera groups and tile layouts](docs/screenshots/personal-panels.webp)

![Saved view profiles available to assign to workstations](docs/screenshots/view-profiles.webp)

</details>

### Camera enrollment

![Camera enrollment with LAN discovery results and guided setup](docs/screenshots/camera-enrollment.webp)

<details>
<summary>Guided setup with a local account or QR photo</summary>

![Guided enrollment with a local camera account and a QR-photo option](docs/screenshots/camera-guided-setup.webp)

</details>

### PTZ and per-lens camera controls

Compatible IP cameras show a live preview, movement and zoom controls, and saved
positions. The screenshots below use a generated camera preview and sample
settings. Available controls depend on the camera and selected lens.

#### Image

The **Immagine** tab shows brightness, contrast, saturation, sharpness, day/night
mode and backlight compensation.

![Immagine tab with picture settings, a generated camera preview, PTZ controls and saved positions](docs/screenshots/camera-controls.webp)

#### Video

The **Video** tab shows resolution, encoding, frame rate and bitrate separately
for the main and secondary streams.

![Video tab with separate settings for the main and secondary video streams](docs/screenshots/camera-controls-video.webp)

#### Motion detection

The **Rilevamento movimento** tab shows sensitivity, detection zones and
the schedule for detecting motion.

![Rilevamento movimento tab with the camera's motion detection settings](docs/screenshots/camera-controls-motion.webp)

#### Recording

The **Registrazione** tab shows the camera's microSD recording schedule,
stream selection and pre-event and post-event durations.

![Registrazione tab with the camera's microSD recording settings](docs/screenshots/camera-controls-recording.webp)

#### Name, date and overlays

The **Nome, data e sovrimpressioni** tab controls the name shown on the video,
the date and time display, and the position and style of the text.

![Name, date and overlays tab with a demo camera name, date format, text positions and display style](docs/screenshots/camera-controls-osd.webp)

#### Speaker volume

The **Volume altoparlante** tab sets the output level of the camera's speaker.

![Speaker volume tab showing a sample output level and the save button](docs/screenshots/camera-controls-speaker.webp)

### Playback, recording and recovery

![LocalCamHub recorded events with a demo recording and the list of available clips](docs/screenshots/recorded-events.webp)

<details>
<summary>Scheduled microSD copies and continuous recording</summary>

![Archive settings for camera selection, scheduled microSD copies and historical recovery](docs/screenshots/archive-configuration.webp)

![Continuous recording settings with motion optimization and retention controls](docs/screenshots/archive-motion.webp)

</details>

### License plate recognition

![Recognized plate history showing a partial search and grouped passages from generated vehicle scenes](docs/screenshots/plate-history.webp)

<details>
<summary>Passage details, linked playback and recognition settings</summary>

![Grouped plate passages with OCR confidence, cropped plate and original frame](docs/screenshots/plate-passage.webp)

![Playback of the demo archive clip linked to a recognized plate passage](docs/screenshots/plate-playback.webp)

![Per-camera license plate recognition settings with reading area and recorded-video sources](docs/screenshots/plate-configuration.webp)

</details>

### Users, workstations and permissions

<details>
<summary>Workstation enrollment and per-camera access</summary>

![Workstation administration with admission, view profiles and station permissions](docs/screenshots/access-permissions.webp)

![User permissions matrix for live video, recordings, movement and settings per camera](docs/screenshots/access-users.webp)

![Preview of a workstation merge with the names, permissions and profiles to keep](docs/screenshots/access-merge.webp)

</details>

<details>
<summary>Windows client distribution and branding</summary>

![Client distribution panel with a prepared demo installer and verified update settings](docs/screenshots/desktop-distribution.webp)

![Branding editor with the demo display name, custom icon and access policy options](docs/screenshots/branding.webp)

</details>

### Phone notifications and integrations

<details>
<summary>Web Push rules, API tokens and MCP</summary>

![Phone alert rules for motion, plates, camera status and archive events](docs/screenshots/phone-notifications.webp)

![Integration settings with scoped API tokens and access expiry](docs/screenshots/api-integrations.webp)

![Signed webhook setup and a disabled demo destination](docs/screenshots/webhook-integrations.webp)

![MCP integration screen for connecting an assistant to the gateway](docs/screenshots/mcp-integration.webp)

</details>

## Install from source

Create a virtual environment, activate it, then install the project:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

Create a loopback-only installation for initial setup:

```powershell
localcamhub --data-dir data init --host 127.0.0.1
```

For LAN access, use the actual server address and subnet, explicitly:

```text
localcamhub --data-dir data init --host <LAN-IP> --network <LAN-CIDR>
```

`init` generates a TLS key/certificate, a server configuration, a loopback MediaMTX configuration, an empty camera file and an access registry. It does not download binaries, change the firewall, install startup entries, contact cameras or create a shared password. New stations require administrator approval by default; automatic admission remains configurable.

Download a verified Windows x64 **MediaMTX** binary from its official publisher and place `mediamtx.exe` in `data/`. The configuration targets the MediaMTX v1.21.2 API used by this implementation; other versions require verification. H.264 conversion and event preparation additionally need `ffmpeg.exe` and `ffprobe.exe` in the same data directory. These tools and vendor SDKs are not part of this repository. See [THIRD_PARTY.md](THIRD_PARTY.md).

```powershell
localcamhub --data-dir data check
localcamhub --data-dir data serve
```

`serve` shows the server icon in the Windows notification area. Its menu opens the server page with the server's own PC identity, the data folder and the log, restarts the video engine, shows the status and stops the server. The icon is the project icon until an administrator chooses a custom name and icon in the branding settings; changes apply without a restart. Use `serve --no-tray` when the server runs without a desktop, for example as a service.

Open `https://<LAN-IP>:9443/video.html`. Establish trust in the generated **public certificate** `data/server.crt` on clients through your normal trusted-certificate procedure, after checking its provenance/fingerprint. Never copy `server.key` to clients and never disable TLS validation.

Default network ports: HTTPS TCP 9443 and WebRTC UDP 8189 on the chosen server address. MediaMTX HTTP signaling TCP 8889, API TCP 9997 and the optional conversion RTSP TCP 18554 stay on loopback. Configure host/network firewall rules deliberately; this project does not alter the global firewall.

## Administration and cameras

On the server, open **Utenti e PC**. For a personal remote administrator, use **Accesso utente → Crea primo amministratore** and read the one-time code from the protected `data/admin_setup.txt`. No setup code is returned by the API and no administrator password is preconfigured.

Add cameras using **Configura telecamere**. The [sample camera configuration](examples/ip_cameras.ini.example) contains no real address or credentials. Camera rights are separate: view, recordings, movement and configuration. When user and station permissions both exist, only their intersection is granted. Existing sessions are rechecked on revocation.

Stations are identified by a persistent browser cookie, not by a submitted name or address. Renaming Windows or a station label does not change its identity. Using another browser/profile or deleting browser data creates a new station. Administrators can assign named view profiles to already connected stations. The **Meet: solo la propria webcam** shortcut limits webcam access while preserving IP camera permissions.

Administrators can manually merge duplicate stations in **Utenti e PC → Unisci PC**. Choose the retained record independently from the source of its name, camera permissions, admission/login rules and assigned view profile. Review both records before confirming. Both persistent identities then resolve to the retained station; a protected backup is saved first and existing sessions reconnect under the selected rules. Personal logins must be repeated. References to the removed webcam channel are migrated; colliding explicit permission rules are intersected, never combined. Browser-local views cannot be copied remotely unless saved as a server view profile.

In **Il mio pannello**, group management has its own toolbar, separate from the Meet/IP camera selection tabs.

The application name/icon are configurable. Configuration headings, camera-name columns and save buttons remain visible while lists scroll. Open clients receive web-interface updates automatically after a complete release and server restart; an open configuration dialog postpones the reload.

To publish a webcam, open:

```text
localcamhub-client --server https://<LAN-IP>:9443 --name "Demo PC"
```

For a viewer, add `--viewer`. The browser asks for camera permission. Microphone acquisition requires separate server consent and an explicit client action; it starts off.

## Optional events and archive

microSD support is model/firmware dependent. Search and acquisition use the native Python command protocol, without loading HCNetSDK. Closed-sample field checks succeeded on C6N, H8c and both C90 lenses, including full decoding.

### Hikvision backend: native or official SDK

By default every Hikvision/EZVIZ function the server uses runs on the native Python protocol (the [IrisOpenVideoLib](iris/README.md) library); no vendor DLL is loaded. Administrators who prefer the official SDK can select it by adding this key to `data/server.json`:

```json
{ "hikvision_backend": "sdk" }
```

| Value | Internal settings and microSD download | Requirement |
| --- | --- | --- |
| `"native"` (default, also when the key is absent) | Native Python protocol | None |
| `"sdk"` | Official HCNetSDK | The SDK installed by the administrator in `data/sdk/` |

The choice is read when the server starts; restart after changing it. `localcamhub check` reports the active backend, and the server refuses to start with `"sdk"` if `data/sdk/HCNetSDK.dll` is missing. No HTTP request can change the backend. microSD search, PTZ (ONVIF), snapshots and live video never depend on it. The vendor SDK is proprietary and **not included or automatically downloaded**: install it only under the vendor's own terms, preserving its files/notices. See the licensing notes in [THIRD_PARTY.md](THIRD_PARTY.md).

### Obtain HCNetSDK from the supplier (optional)

Only needed for `"hikvision_backend": "sdk"`. Download the optional SDK directly from the supplier; it is not bundled, mirrored or automatically downloaded by LocalCamHub.

| Official resource | Link |
| --- | --- |
| Hikvision SDK download page | [Vendor SDK downloads](https://pro-av.hikvision.com/us-en/support/download/sdk/) |
| HIKMICRO download center used for the reference archive | [Supplier download center](https://www.hikmicrotech.com/en_us/support/download-center/tool/) |
| Reference Windows x64 archive: HCNetSDK V6.1.9.4 build20220412 | [Archive hosted by the supplier](https://webassets.hikmicrotech.com/global/asset/14cbb695a8364eb886674747e52fe739.zip) |
| HIKMICRO Materials License Agreement | [Supplier's conditions of use](https://www.hikmicrotech.com/en_us/policy/materials-license-agreement/) |
| Hikvision/HiLook public Materials License Agreement | [Hikvision/HiLook conditions](https://www.hilooksecurity.com/europe/policies/materials-license-agreement/) |

Before downloading, installing or using the SDK, follow the supplier's download procedure and read and accept the agreement applicable to that exact download. These links do not grant permission or replace the supplier's terms. The reference archive SHA-256 is `5ec909d3092edd9589b82abdf412066cdff4ae29c4504543c98a02a8d3b88fc0`; this identifies the integration reference, not a claim that this older SDK is the latest or receives security updates. Other versions require renewed compatibility and license review.

For SDK use, copying and redistribution, refer to the applicable supplier agreement and any required permission from the supplier. LocalCamHub's GPL exception covers only the granting project rightsholders' code; it does not license the SDK. See [THIRD_PARTY.md](THIRD_PARTY.md) for the remaining vendor-side questions.

The automatic archive is **off by default**. Configure a dedicated destination, selected weekdays, one or more times, quota and initial recovery days. Transfers run one camera at a time. Only archive-owned files are rotated oldest first; unrelated files count toward the quota but are not deleted. Incomplete downloads are not recorded as successful and can be retried.

Protect the data directory, event cache and archive as sensitive recordings/configuration. Keep camera clocks and the server timezone consistent. Optional functionality must be checked on the actual camera model; live viewing does not prove recording or PTZ support.

## Integration API (v1) and MCP server

Other programs integrate through the versioned API under `/api/v1/` on the same HTTPS gateway. It has its own authentication: bearer tokens created, revoked and given an expiry by an administrator in **Integrazioni** (next to *Utenti e PC*). Existing cookie, Origin and TLS rules for the browser routes are unchanged; v1 routes never accept cookies and v1 tokens are never accepted by the browser routes.

- Tokens are stored only as SHA-256 hashes in the protected `api_integrations.json`; the secret is shown once.
- Each token is bound to an existing user and inherits that user's per-camera permissions; explicit scopes restrict it further: `cameras:read`, `snapshot`, `live:view`, `events:read`, `plates:read`, `recordings:read`, `diagnostics:read`, `settings:read`, `ptz`. Live view, PTZ, plates, recordings and settings are off by default. No v1 route writes camera settings or deletes data.
- Endpoints: cameras and status, JPEG snapshots, receive-only WebRTC live view (WHEP signalling proxied to the video engine, video only, sessions closed as soon as the token or permission is revoked), recent motion/plate events, plate search, archived clip listing and download, archive diagnostics, read-only settings, PTZ, a Server-Sent Events stream and signed outgoing webhooks (HMAC-SHA256, only to administrator-approved destinations, never loopback, link-local or the server itself).
- Per-token rate limits, consistent JSON errors, an audit log in `log/api_audit.log` without secrets, query strings or plate text, and an OpenAPI document at `/api/v1/openapi.json` (copy in [docs/openapi-v1.json](docs/openapi-v1.json), regenerated by `python tools/export_openapi.py`).

`localcamhub_mcp.py` is an MCP server (stdio, optional local streamable HTTP) that lets an AI assistant use the gateway through the v1 API with a token, always verifying the gateway certificate. Install it with `pip install "localcamhub[mcp]"`. See [docs/API.md](docs/API.md) and [docs/MCP.md](docs/MCP.md).

## Phone notifications (Web Push)

Users can opt in from **Funzioni › Notifiche sul telefono** to receive standard Web Push notifications (VAPID, RFC 8030/8291/8292) on Android and on iOS/iPadOS 16.4+ from the Home Screen web app. Rules are per user and device: cameras, motion time windows, recognized plates (all or a watch list), camera offline/online, archive/microSD errors and low disk (administrators), quiet hours and debounce. Camera permissions are re-checked before every send; plate text and previews are off by default. The phone must trust the gateway certificate: `localcamhub.py phone-ca` prepares a name-constrained local CA (LAN addresses only) and a second HTTPS port for phones (default 9444), leaving `server.crt` and Windows PCs unchanged; the CA is installed once per phone. The server needs outbound HTTPS to the browser push services. Alternative channels (ntfy, Telegram, Pushover, Home Assistant webhook) are prepared but disabled. See [PUSH_NOTIFICATIONS](docs/PUSH_NOTIFICATIONS.md) and the [sample push configuration](examples/push.ini.example).

## Development and tests

The application package separates the [server](localcamhub_app/server/), [clients](localcamhub_app/client/), [camera support](localcamhub_app/cameras/), and [license plate recognition](localcamhub_app/plates/). Configuration examples are in [`examples/`](examples/).

```powershell
python -W ignore -m unittest discover -s tests -p 'test_*.py'
node --test "tests/js/test_*.js"
python tools/check_public_tree.py
```

Python tests are in [`tests/`](tests/), JavaScript tests in [`tests/js/`](tests/js/), and shared test data in [`tests/fixtures/`](tests/fixtures/). Tests use temporary directories, fake credentials and mocked cameras. They do not validate every physical camera. The JavaScript suite uses Node.js 22 or later.

Editable installs serve `site/`; wheel installs include the same assets under `share/localcamhub/site`. All runtime configuration is separate under `--data-dir`; `LOCALCAMHUB_DATA_DIR` can supply its default. The camera SDK worker uses `LOCALCAMHUB_SDK_DIR`, set by the server to its own `data/sdk/`.

There is no dependency on a corporate script tree, deployment agent, cloud account, Dropbox directory or pre-existing server. See [Italian installation notes](docs/INSTALL.it.md), [security](SECURITY.md), [contributing](CONTRIBUTING.md) and the [publication gate](docs/PUBLIC_RELEASE.md).

## Grouped panels, direct recording and network settings

The custom panel supports named groups, drag-and-drop ordering and moving cameras
between groups, and per-camera 1× / 2× / 4× frames. Configured panels open first.
View profiles retain group ordering and sizes, filtered by each recipient's rights.

On the server, **Archivio eventi** configures direct video-only RTSP recording,
disabled by default. Select IP channels and MP4 (H.264 conversion) or MKV (original
codec). FFmpeg is required; this path never uses the vendor SDK. Recordings use
approximately one-minute segments with possible brief reconnection gaps. This is
not a guarantee of gapless capture. MP4 conversion consumes server CPU.

Direct recordings and scheduled microSD copies can share the archive directory.
Each uses its own quota and rotates the oldest eligible managed videos first.
Unrelated files count against quota. The preview cache has its own limit. Choose **Server** in the event
viewer to browse/download these recordings. Scheduling and initial history apply
to SD retrieval; direct recording starts at activation.

The server-only archive dialog includes configurable HTTPS, WebRTC UDP and internal
MediaMTX ports, plus free internal-port selection. Internal changes restart the
engine while keeping the gateway and access registry. HTTPS changes require an
application restart and client URL changes; UDP changes require appropriate host
firewall rules. Initialization also accepts `--port`, `--rtc-port`, `--webrtc-port`,
`--api-port` and `--rtsp-port`. Ports must be distinct integers from 1024 to 65535.


## Client desktop, access and recognized plates

Run the Windows desktop client with `avvia_vid.py` or build it with `avvia_vid.spec`.
Install optional client dependencies with `pip install ".[client]"` and build using
its spec. Place the verified executable in the server data folder under
`client-binary/avvia_vid.exe`. **Distribuisci client** prepares a ZIP with the server
URL, public certificate and installer, available before web login. No passwords or
private keys are included. Updates default to verified HTTPS; an optional shared
folder supports `{Dropbox}` and `{OneDrive}` prefixes. The native client caches a
verified unchanged release and keeps three earlier versions.

Remote ordinary web access requires a user login by default. Installed clients
follow the station approval/permission policy automatically, unless the existing
client-login option is enabled. Local server access stays automatic by default;
its optional login protection requires an enabled administrator with a password.
The last such administrator cannot be removed while protection is enabled. New
passwords need at least nine characters with lowercase, uppercase, digit and symbol.
Existing password hashes are retained.

All camera tabs support independent ordering and 1x/2x/4x sizes. **Riordina** is a
single tab-bar toggle; individual drag handles and the favorite control were removed.
The camera name appears above a single row of action icons.

Optional local CPU plate recognition is configured per IP channel under
**Riconoscimento targhe**. Install `pip install ".[anpr]"`, build `plate_worker.spec`,
and provide the external model files documented in THIRD_PARTY.md. No camera is
selected by default and the application does not download models at runtime.
**Targhe riconosciute** provides a dedicated daily, camera-filtered history with
plate crop, timestamp, confidence and playback near the reading time. Readings
require the camera's recordings permission. Historical text-only readings do not
have retroactive screenshots. Archived videos open near the reading time. If no matching video is archived,
**Cerca video su microSD** searches that camera and lens around the timestamp,
then prepares playback through the existing SD adapter. Missing, ongoing or
overwritten recordings are reported clearly.

Crops and full frames count toward the microSD quota and follow the configured
plate-history retention. Video rotation can remove a linked clip while its
reading and images are still available. If no
archive folder was configured, the first crop creates `recordings` within the
server data directory, preserving the configured quota and leaving SD/live
recording disabled. Reading metadata and images expire after the chosen retention
(default seven days). Older text-only readings may have no image.
Automatic readings require visual confirmation; no plate accuracy guarantee or
full physical-camera validation is claimed.

The plate-recognition configuration also offers **Video associato alle targhe** for
each channel: existing videos (default) or a dedicated continuous server recording.
The latter runs while recognition is enabled for that channel and uses the archive's
folder, format and quota. If no folder was configured, saving this choice prepares
`recordings` in the server data directory. Turning this choice off preserves any
independent manual recording selection in the archive; selecting the same channel
in both places records it only once.

Plate-history access is **off by default**, including existing users/stations and the
server browser. In **Utenti e PC**, select a user or station, check **Abilita Targhe
riconosciute**, and save. Consent from either the station or its active/assigned user
is sufficient, but only cameras with effective recordings permission are included.
The user/station camera-permission intersection is unchanged. Administrator status
alone does not grant this module. Permission profiles do not toggle this separate
account/station setting. Both history buttons stay hidden while access is off.
Revocation also blocks existing image/video-job links from plate history. The server's
recognition/recording configuration remains separate from permission to consult it.


### Recover duplicate station identities

The desktop station cookie is persistent for one year; the access session remains
temporary. The gateway refreshes the validated station cookie on each heartbeat,
also repairing older desktop clients. Names and IP addresses never prove identity.

For an operator-approved recovery, place `access_registry.recovery.json` beside
the private server registry, then restart the gateway. The plan contains `version: 1`,
a fresh 32-character hexadecimal `id`, and `merges`, a list of `keep` / `duplicate`
registry-ID pairs. Only explicitly listed identities are joined. The retained record
keeps its settings and accepts the duplicate cookies as private aliases. A protected
`access_registry.before-pc-recovery-<id>.json` backup is written before the change;
the consumed plan is renamed `access_registry.recovery.applied-<id>.json`.
Keep these runtime files private and outside Git and client packages. Invalid plans
fail closed without modifying the registry; referenced duplicate channels must be
resolved before a merge can proceed.

### Native SD transport

The SD worker now calls `native_recordings` / `camera_native`; no camera, credential,
key or vendor binary is embedded. Existing event identifiers and archive accounting
remain compatible. An explicit transfer-end block and verified MP4 duration are
required; incomplete files are discarded. Native keyframe preroll is retained so
the requested recording tail is not cut off. Network failures are retryable; bad
credentials, cancellation and quota failures are not retried automatically.

`camera_native_auth.py` contains narrowly adapted Apache-2.0 helpers from
[pyEzvizApi](https://github.com/RenierM26/pyEzvizApi), pinned to revision
605e5bad78b073984cf466b9f2ca6d9e5beb7ba8. Attribution, modifications and the complete
license are retained under `third_party/pyezvizapi/`. The project license and the
existing vendor-side publication gate remain unchanged.


### Native internal settings

Since 2026-11-30 every settings group (image, OSD, motion, encoding, speaker volume,
microSD recording) uses the native implementation on every lens
(`camera_control.NATIVE_DEFAULT_GROUPS`), after read/save/restore checks on the
available models. With `"hikvision_backend": "sdk"` the same groups use the official
SDK instead. The private Python argument `camera_control.run(..., _native_settings=True/False)`
forces one path for test tools only. The functions the server uses and their
verification are listed in [SERVER_SDK_SURFACE](docs/SERVER_SDK_SURFACE.md); this does not
establish coverage of the entire official SDK.

Full inventory, coverage limits and the production gate: [SDK_COVERAGE](docs/SDK_COVERAGE.md).

## Persistent installed-client recognition (2026.10.23.2)

The native client receives a separate persistent desktop credential. Only its digest is stored against the existing station identity. Restarting the gateway or signing out of a personal account therefore preserves native-client recognition. An automatically opened password dialog closes when native access becomes available; a deliberately opened administrator login stays open.

Update both server and client through the existing distribution channel. Ordinary remote browsers still require web login; personal login requirements, approval, disabled devices and camera permissions remain enforced. Names and network addresses do not identify installed clients. No credential is included in distribution packages, URLs or configuration. Earlier enrollment request/response formats remain compatible.
