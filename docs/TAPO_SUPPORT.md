# Tapo cameras and LAN discovery

The current integration uses local RTSP and ONVIF, with no Tapo library, cloud
login, pairing or Wi-Fi configuration. Existing Hikvision/EZVIZ cameras keep
their current provider and SDK behavior. New discoveries are suggestions: the
administrator reviews and saves a camera explicitly.

## Camera connection

Select provider `tapo`, RTSP port 554 and ONVIF port 2020. Create a dedicated
**Camera Account** in the Tapo app; it is separate from the TP-Link ID. A manufacturer setup QR is an identity hint and does not guarantee that
account or bypass authentication. An explicitly encoded local RTSP URL with
user information can prefill its camera credentials in the browser only;
Wi-Fi passwords and provisioning tokens are never treated as Camera Accounts.

Use `/stream1` for the main quality or `/stream2` for the lower quality of the
same lens. Supported dual-lens models can expose `/stream6` and `/stream7` for
the telephoto lens; select paths explicitly rather than counting two qualities
as two physical lenses. ONVIF availability may cover only the wide-angle view.

Most mains-powered models expose RTSP/ONVIF Profile S; battery/solar models and
some doorbells have restrictions. Hardware revision, firmware, region and power
mode matter. Profile S does not establish two-way audio or microSD playback.
Confirm the exact model in the manufacturer's compatibility information:
[TP-Link connection guide](https://www.tp-link.com/us/support/faq/2680/),
[TP-Link RTSP/ONVIF questions](https://www.tp-link.com/uk/support/faq/4465/).

The application permits live viewing and its own continuous recording through
the existing video/archive path and quota. Tapo SDK-specific internal settings
and microSD events are not implemented in this batch: the UI hides these
features and backend settings reject a non-Hikvision provider before SDK startup.
ONVIF PTZ is offered only after the device actually reports the relevant
capabilities. Physical results are limited to the LAN discovery check below;
live video, recording and PTZ on real Tapo units are still unverified, and
synthetic tests do not constitute a verified model-support list.

## Field check: LAN discovery (December 2026)

Read-only discovery on one owner LAN with nine Tapo units. No credentials were
sent and no configuration, stream or motor state was changed.

| Model | Units | Result |
| --- | --- | --- |
| C310 | 3 | Multicast WS-Discovery reply, TCP 554 and 2020 open. Identified as Tapo from the ONVIF `name` scope. |
| C200 | 2 | As C310. |
| C100 | 1 | No reply to multicast WS-Discovery in repeated runs; replies to the same probe sent by unicast. TCP 554 and 2020 open. |
| C246D | 1 | TCP 554 and 2020 not answering, only 443 and 8800: RTSP/ONVIF off until a Camera Account exists. |
| C110 | 1 | As C246D. |
| D235 (doorbell) | 1 | As C246D; RTSP support of this model not confirmed. |

The units report the bare model as `hardware` (for example `C310`), no
`manufacturer`, and the brand only in the `name` scope (`Tapo C310`).
Discovery therefore uses the name as a fallback vendor hint when hardware
and manufacturer do not identify the vendor; it never overrides them. After
the TCP check finds port 2020 open, discovery sends one unicast WS-Discovery
probe to that LAN host on UDP 3702, within the same 9-second budget, so a
camera such as the C100 is identified as well. Both behaviors are covered by
offline tests reproducing these replies.

## Field check: live video (December 2026)

All nine units accepted one shared Camera Account and streamed RTSP over TCP:
- eight send H.264 with G.711 audio;
- the D235 doorbell sends H.265, converted to H.264 in compatible mode;
- the C246D second lens answers on `/stream6` and `/stream7`.

Two findings changed the code:
- **RTSP Digest.** The units send a Basic challenge first and then a Digest one,
  and reject an `algorithm` parameter they did not ask for. The probe now
  prefers Digest whatever the order, and echoes `algorithm` only when the
  challenge names it, as FFmpeg does.
- **Bandwidth.** Nine `/stream1` main streams at the same time saturated the
  owner's Wi-Fi: pings of several seconds and up to 70% loss on the farthest
  units. With `/stream2` the total fell to about 2 Mbit/s and every source
  connected. The units with weak signal still drop and reconnect by
  themselves, which is a coverage issue, not a software one. Use `/stream2` for
  camera walls and keep `/stream1` for the few units near the access point.

## Field check: ONVIF functions (December 2026)

`tools/onvif_field_check.py` in IrisOpenVideoLib, run on the nine owner units.
It is read-only, except PTZ, which is reversible: temporary preset, short
pulses, return, removal.

| Model (firmware) | Units | Auth, information, profiles, stream URIs | JPEG snapshot | PTZ |
| --- | --- | --- | --- | --- |
| C310 (1.3.16) | 3 | OK | Refused | None (fixed) |
| C200 (1.3.17) | 2 | OK | Refused | Pan/tilt, no zoom, no home. 8 presets at most, all 8 in use. |
| C100 (1.3.17) | 1 | OK | Refused | None |
| C110 (1.5.2) | 1 | OK | Refused | None |
| C246D (1.1.6) | 1 | OK. ONVIF exposes one lens plus `/stream8`; the telephoto lens only via RTSP `/stream6`/`/stream7`. | Refused | Pan/tilt, presets. Full round trip verified: preset, four pulses, return, removal. |
| D235 (1.2.2) | 1 | OK | Refused | None |

Findings:
- **Snapshots.** All units refuse `GetSnapshotUri`. A JPEG has to come from
  the RTSP stream, as guided enrollment already does with FFmpeg.
- **Clocks.** Every unit was about 70 s behind the PC. The WS-Security
  timestamp already follows the camera clock.
- **Preset list.** With a full list, the C200 answers `SetPreset` with success
  and saves nothing. The driver now reads `MaximumNumberOfPresets` and refuses
  the save before sending it. The owner's 8 presets stayed untouched.
- **Weak Wi-Fi.** One C200 sometimes did not answer ONVIF during the motion
  run. Its PTZ motion is the same model as the unit already checked.

## Shared Camera Account

**Configura telecamere → Account Tapo comune** applies one Camera Account to
several configured Tapo cameras. The server first checks the RTSP port of each
selected camera without credentials, then sends one authenticated RTSP
DESCRIBE per camera, one camera at a time, and stops at the first credential
rejection so the same wrong password cannot approach the lockout of other
accounts. Rejections share the in-memory register of guided enrollment (three
in 30 minutes per address). Credentials are saved only where the camera
accepted them; the password is never returned to the browser. Cameras whose
second lens path does not answer keep their credentials but stay as they were.

## Manual discovery

`POST /api/ip-cameras/discover` with `{}` sends bounded WS-Discovery probes on the
configured server interface. `{"tcp_scan":true}` optionally checks only local
ports 554/2020, with a maximum of 254 LAN addresses and 16 short concurrent TCP
connections. No video stream or camera authentication is opened by discovery.
There is one scan at a time, a 30-second cooldown, a 9-second overall discovery
budget, 64 results and bounded XML/datagrams. `{"action":"cancel"}` stops it.

These endpoints require an authorized global administrator and the exact HTTPS
Origin; ordinary camera configuration permission does not authorize a LAN scan.
Authorization is checked again before returning results. The configured LAN and
server address are authoritative; a caller cannot supply another destination,
network, port or URL. XAddr URLs must match the UDP source, are never fetched,
and cannot redirect the server. Results and identity hints are not persisted.

`POST /api/ip-cameras/identify` accepts an already-decoded `hint` object with
optional host/model/label/manufacturer/MAC/device ID. It drops credentials and
URLs. QR image decoding stays in the browser. Unknown hardware stays `generic`;
an open port alone never assigns a proprietary provider.

A read-only field check contacted the owner-selected first camera using two
unicast UDP probes before a three-second LAN multicast check. The first camera
returned two valid replies; multicast found two already-configured devices.
This ran bound to a workstation interface, not through the production server
API. A silent multicast reply remains unverified, not proof of incompatibility.
No configuration, credentials, stream or motor state was changed.

## Protocol research and dependencies

The owner-supplied [GitHub topic](https://github.com/topics/tplink-tapo) contains
several unofficial approaches. [appgotapo](https://github.com/KusoKaihatsuSha/appgotapo)
and [tapo-v4-protocol](https://github.com/freeKC/tapo-v4-protocol) identify their
code as MIT-licensed. Their implementations are not copied or installed here.
The latter discusses newer authenticated local control and media/download
protocols, with different credentials from the standard RTSP Camera Account;
that is a separate future integration requiring real Tapo hardware and tests.
Do not replace the working Hikvision recording provider with a Tapo protocol.

The discovery implementation is original project code using Python's standard
library and [WS-Discovery](https://docs.oasis-open.org/ws-dd/discovery/1.1/os/wsdd-discovery-1.1-spec-os.html).
No additional Python dependency or proprietary SDK is required for this batch.
