<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Beyond the SDK: LAN alternatives for what HCNetSDK cannot reach on C6N, H8c and C90

State on 2026-11-27: **offline catalogue and private read candidates only.** No camera,
no EZVIZ cloud and no other network device was contacted for this work, not even
read-only (the owner's cameras were under a physical write test in another session).
Every candidate below is "never answered on a camera" unless the evidence column says
`verified`. Nothing here is reachable from an HTTP route, a worker or `camera_control`.

| Piece | Content |
| --- | --- |
| `camera_native_ezviz_isapi.py` | 17 named GETs through the existing STDXML tunnel `0x117000` (extends `camera_native_stdxml` without modifying it), outcome classes with element/key names only, strict `connectMode` projection, guarded servicesSwitch PUT |
| `camera_native_alt_reads.py` | 11 alternative config GETs whose request form the original SDK emitted on the loopback bench, reply-shape classes, lens-1/lens-2 verdict |
| `tools/ezviz_alternatives_check.py` | owner-run read-only probe (native only, socket guard, one camera at a time) |
| `test_native_ezviz_isapi.py`, `test_native_alt_reads.py`, `test_ezviz_alternatives_check.py` | loopback fakes only |

## Sources (read as text, nothing executed, no code copied)

- pyEzvizApi, Apache-2.0, pinned revision `06d7783509da10ced86cd04c1ae842a996b08070`
  (`pyezvizapi/hcnetsdk.py`) and HEAD `57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772` of
  2026-11-27 (code moved to `pyezvizapi/streaming/local/hcnetsdk/` and `cloud/cas.py`).
  Repository-level Apache-2.0 licence, no NOTICE file, no per-file headers.
- Home Assistant community thread 790816 (2024-11-05): a capture of the EZVIZ PC client
  sending `GET /ISAPI/Smart/capabilities` to an EZVIZ CP7 whose LAN mode opened port
  8000 (the transport of that GET and the reply are not shown).
- Hikvision ISAPI documentation (open.hikvision.com) for the standard paths, JSON
  variants and channel/track conventions. These are Hikvision firmware conventions;
  EZVIZ firmware compatibility is the very thing to test.
- Repository evidence: `docs/native-physical-read-audit-2026-11-27.json`,
  `camera_native_config_table.py` (requests of the original SDK V6.1.9.4 on the bench),
  `docs/SDK_COVERAGE.md`.

What the public material does **not** contain (both pyEzvizApi revisions): any other
`/ISAPI/EZVIZ/...` path than the three below, recording-plan writes, image writes,
PTZ preset/position on the command port, a BSSID in the AP survey, VCA/smart/motion
configuration, LAN alarm subscription, and a way to derive the EZVIZ local AES key
without the cloud.

## Wire forms

**Tunnel GET** (identical to `camera_native_stdxml.isapi_tail`, compared there with the
SDK): command `0x117000`; tail = 8 zero bytes + `BE32(12+n)` + `BE32(n)` + `LE32(1)` +
`GET <path>\r\n`. Reply: 16-byte header (size, opaque, status, 0); status 13 with size
16 = refused (SDK error 23); otherwise body = `LE32(len)`, `0`, `LE32(1)` + XML/JSON.
An ISAPI `ResponseStatus` (XML or JSON) is a failure even though the SDK returns TRUE.

**Config GET** (`camera_native_config.build_request`, the SDK's bench form): 32-byte
header (size, family, auth word, wire command, client IPv4, session id, 8 bytes; channel
BE16 at bytes 30:32 where the SDK puts it) + optional BE32 channel tail.

## Catalogue per gap

Class: R = read, W = write. Risk: what can go wrong on the camera. Priority 1 = probe
first. "Probe" = step of `tools/ezviz_alternatives_check.py`.

### Control sample

| Request | Evidence | Expected schema | Class / risk | State |
| --- | --- | --- | --- | --- |
| `GET /ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json` | verified on C6N, H8c, C90 | `{"servicesSwitch":{"hiksdk","web","rtsp"[,"upnp"]}}` 0/1 | R / none | probe step 1; the run stops if it does not answer |
| `PUT` same path, body `{"servicesSwitch":{...}}` | public code | `{"statusCode":1,...}` | W / turning `hiksdk` off closes port 8000 for this channel | `put_services_switch`, `_allow_write=True`; `hiksdk: false` refused; never sent to a camera |

### C90 recording schedule (GET1004 status 13 / SDK error 23)

| Request | Evidence | Expected schema | Class / risk | Priority / state |
| --- | --- | --- | --- | --- |
| GET_RECORDCFG 108: wire `0x20220`, family `0x63000002`, BE32 channel tail + header channel | SDK bench form, 268-byte reply accepted | legacy `NET_DVR_RECORD`: all-day flags, 7x4 schedule slots, record/pre-record time | R / none | 1, probe `record_legacy` (lens 1, 2, 1) |
| GET_RECORDCFG_V40 1008 | SDK bench | same wire `0x110020` as V30 | - | **no alternative**: the SDK sends the refused request |
| `GET /ISAPI/ContentMgmt/record/tracks/101` (and `/201` for lens 2) | hypothesis (Hikvision track id = channel x 100 + stream) | `Track` / `TrackSchedule` / `ScheduleBlock` | R / none | 1, probe |
| `GET /ISAPI/ContentMgmt/record/tracks?format=json` | hypothesis | JSON track list | R / none | 2, probe |
| record plan in the EZVIZ app/cloud | cloud API | - | excluded (never call the cloud) | - |

### C90 second-lens image parameters (GET1067 "no channel selector")

The bench shows that the SDK **does** put the channel in header bytes 30:32 of GET1067
(`camera_native_config_table`: header channel True). The physical check found C90 lens 2
"equal SDK vs native", but nobody compared lens 2 with lens 1: if they are the same
bytes, the selector is ignored.

| Request | Evidence | Expected schema | Class / risk | Priority / state |
| --- | --- | --- | --- | --- |
| GET1067 header channel 1, 2, 1 again | SDK bench + physical (equal SDK/native) | 152-byte `NET_DVR_CAMERAPARAMCFG` | R / none | 1, probe `ccd_lens_select`: verdict same / differs / volatile |
| GET_CCDPARAMCFG_EX 3368 / GET_ISP_CAMERAPARAMCFG 3255: wire `0x111096`, family `0x63000102`, header channel | SDK bench, reply size never measured | `NET_DVR_CAMERAPARAMCFG_EX` (size unknown) | R / none | 1, probe `ccd_ex`, `isp_camera` (shape only) |
| `GET /ISAPI/Image/channels/2` (+ `?format=json`), control `/ISAPI/Image/channels/1?format=json` | hypothesis | `ImageChannel` (IrcutFilter, Exposure, WDR, BLC, Color...) | R / none | 2, probe |

If GET1067 lens 2 "differs" on the C90, the image apply limit "first lens only" can be
revisited with a separate physical write test (SET1068 also carries the header channel).

### PTZ: legacy stop rejected, preset recall without movement, position not tracking

pyEzvizApi HEAD sends movement on `0x00030203` with tail (channel, command, speed) and
stop as `-(command+1)`, observed on a CS-C6N: **the same encoding** as
`camera_native_ptz` (`~command`), so it is not an alternative for the rejected stop.
Production keeps ONVIF Stop/GotoPreset.

| Request | Evidence | Expected schema | Class / risk | Priority / state |
| --- | --- | --- | --- | --- |
| GET_PRESET_NAME 3383: wire `0x113413`, channel | SDK bench, 104 bytes | `NET_DVR_PRESET_NAME` (number, name, pan/tilt/zoom position) | R / none | 2, probe `preset_name` |
| GET_PRESET_NUM 3226: wire `0x11301d` | SDK bench, size unmeasured | preset count | R / none | 2, probe (shape) |
| GET_PTZ_CTRL_INFO 1715: wire `0x11152c` | SDK bench, size unmeasured | PTZ control state | R / none | 2, probe (shape) |
| `GET /ISAPI/PTZCtrl/channels/1/status` | hypothesis | `PTZStatus/AbsoluteHigh` (elevation, azimuth, zoom) | R / none | 1, probe: a position read that may track motion |
| `GET /ISAPI/PTZCtrl/channels/1/presets` | hypothesis | `PTZPresetList` | R / none | 2, probe |
| ONVIF `GetStatus` (PTZ service, port 80) | ONVIF standard | `PTZStatus/Position` | R / none | 2, not in this probe (HTTP); `camera_onvif` has no GetStatus yet |
| ISAPI `PUT .../continuous`, `.../presets/<n>/goto` | hypothesis | ResponseStatus | W / motion | not implemented; only after a read answers |

### Wi-Fi AP / BSSID selection

| Request | Evidence | Expected schema | Class / risk | Priority / state |
| --- | --- | --- | --- | --- |
| `GET /ISAPI/EZVIZ/IPC/System/Network/connectMode?format=json` | hypothesis (GET of a resource the public code only PUTs) | `{"ConnectMode":{"mode":int}}` | R / none | 2, probe + strict `connect_mode()` |
| `GET /ISAPI/System/Network/interfaces/{1,2}/wireless/accessPointList` | hypothesis | `accessPointList/accessPoint` (ssid, mode, security, channel, signal); BSSID presence unknown | R / short radio survey | 1, probe (names only, no SSIDs saved) |
| `PUT /ISAPI/EZVIZ/IPC/System/netConfigAndVoiceFileUpload?format=json` `{"NetConfigAndVoiceFileUpload":{ip,port,bssid,ssid,passwd,security}}` | public code (provisioning) | none parsed publicly | W / carries the Wi-Fi key; meant for AP-mode setup, may drop the camera off the network | **not implemented**; the only public BSSID input |
| `PUT .../Network/connectMode?format=json` `{"ConnectMode":{"mode":1}}` | public code (exit AP mode) | none parsed | W / disconnection | not implemented |
| `/ISAPI/System/Network/interfaces/<id>/wireless` | Hikvision docs | profile with key | R but secret | not probed |

The legacy survey (`NET_DVR_GET_AP_INFO_LIST`, 52-byte entries) has no BSSID in either
pyEzvizApi revision. Without a BSSID-bearing read, AP selection stays unverified.

### VCA / smart events (VcaDevAbility unanswered)

| Request | Evidence | Expected schema | Class / risk | Priority / state |
| --- | --- | --- | --- | --- |
| `GET /ISAPI/Smart/capabilities` | public capture (EZVIZ PC client, CP7) | `SmartCap` with `isSupport*` booleans | R / none | 1, probe |
| same `?format=json` | hypothesis | JSON | R / none | 2, probe |
| `GET /ISAPI/System/Video/inputs/channels/1/motionDetection` | hypothesis | `MotionDetection` (enabled, grid, sensitivity) | R / none | 2, probe |
| GET_VCA_CTRLCFG 165 (148 bytes), GET_RULECFG 153 (1740), GET_TRACK_CFG 161 (132), GET_MOTION_TRACK_CFG 3228 (68) | SDK bench | VCA structures | R / none | 2, probe (shape) |

### Motion / alarm push

| Path | Evidence | Class / risk | State |
| --- | --- | --- | --- |
| native arming `0x111020` + pushed frames | SDK bench (`camera_native_alarm`, loopback only) | changes device state (registers a listener); needs its own go-ahead | implemented, never armed on a camera; not part of the read-only probe |
| `GET /ISAPI/Event/capabilities?format=json` | hypothesis | R / none | probe |
| `GET /ISAPI/Event/notification/alertStream` | Hikvision docs | long-lived multipart stream | catalogued, not probed (not a single tunnel reply) |
| ONVIF events (PullPoint) | ONVIF standard | subscription on port 80 | catalogued; EZVIZ support unknown |
| EZVIZ cloud/MQTT push | cloud | - | excluded |

### The commands refused by all three models

The audit lists 71 distinct names refused with status 13 by C6N, H8c and C90. Two are the
STDXML functions, refused only on standard XML paths (servicesSwitch answers). Five have
a newer version that answers: GET_DEVICECFG -> _V40, GET_PICCFG and _EX -> _V30,
GET_SHOWSTRING and _EX -> _V30. Most of the rest are network services, NVR/ITS/plate,
maintenance and image extras that EZVIZ firmware does not expose on the command port.
The probe tests one cheap discriminating hypothesis: the EZVIZ tunnel may route JSON
(`?format=json`) only. `system_capabilities_json`, `event_capabilities_json`,
`image_channel_1_json` and `record_tracks_json` are JSON variants of paths refused in XML.
If they also return status 13, the tunnel is per-path (EZVIZ namespace only) and
nothing public maps the refused commands to another LAN request.

### 8 historical `incomplete_transfer` SD downloads

No new read path is proposed: the by-name download `0x30101` (serializer compared with
the SDK, no physical transfer) and RTSP track playback remain the only LAN alternatives;
`POST /ISAPI/ContentMgmt/search` has read semantics but is a POST and stays outside the
GET-only gate. Diagnosis needs the attribution data of `sd-diagnostic-attribution-audit.json`
from a future failure, not a probe.

### EZVIZ local framing (magic `9E BA AC E9`)

Fully public framing (pyEzvizApi): 32-byte big-endian header (magic, version
`0x01000000`, sequence, marker, 2 zero bytes, u16 command, status `0xFFFFFFFF`, body
length, reserved); commands `0x2011/0x2012` preview setup, `0x2013/0x2014` pre-start and
stop, `0x3105/0x3106` stream setup; XML `<Request>` bodies; AES-128-CBC/PKCS#7 with the
fixed IV `"01234567"` + 8 zero bytes; trailer = 32-byte lowercase hex MD5 of the
ciphertext; ports from cloud metadata (9010/9020 quoted). **The AES key is the CAS
operation key issued by the EZVIZ cloud** (`getDevOperationCodeEx`); the public code
never derives it from the verification code alone. The ECDH variant also needs a cloud
key. It is a preview/stream protocol, not configuration. Decision: **not implemented**
(key derivation not determinable without the cloud, which this project never calls;
preview already works through RTSP).

## Physical procedure (owner, after an explicit go-ahead)

Not before the other session's write test has ended. One camera at a time, outside
critical hours, test PC with the source checkout, never the production server, never
via HTTP. Only reads; the tool refuses everything else before sending.

1. `python tools/ezviz_alternatives_check.py plan` and review the steps (offline).
2. First camera C6N: `python tools/ezviz_alternatives_check.py run --ini <ip_cameras.ini>
   --camera <name> --captures <folder outside the repo> --pause 1.5`. The tool logs in
   natively, sends servicesSwitch first and stops if it does not answer, then each GET
   once (lens-2 steps only when the login reports two lenses), then logs out.
3. Read the printed outcome lines. Stop the campaign if the result is not `complete`,
   if the camera became unreachable, or on any `guard_refused` (a bug: report it).
4. Repeat for one H8c, then one C90 (lens 2 is selected automatically).
5. `python tools/ezviz_alternatives_check.py summarize --captures <folder> --date <day>
   --audit docs/ezviz-alternatives-audit-<day>.json`; commit only that audit (classes,
   names, lens verdicts; no values or identities).

Reading the outcomes: `answered_json`/`answered_xml` -> a real alternative, next step is
a strict schema module and an SDK-independent comparison; `isapi_status` -> the path is
routed but not supported; `wire_refused` -> status 13 like the SDK; `no_reply` ->
unverified, never "unsupported"; config `differs` for `ccd_lens_select` -> GET1067 header
channel selects lens 2; `same` -> the selector is ignored (or both lenses are equal:
change a lens-2 setting in the EZVIZ app and re-run only that step to tell them apart).

## Not verified

Every hypothesis row above, every expected schema except servicesSwitch, any write,
any EZVIZ-namespace path other than servicesSwitch, the reply size of the four
unmeasured config GETs, and whether a JSON or ISAPI answer would match what the SDK
path shows elsewhere. The production SDK and `docs/SDK_COVERAGE.md` counts are unchanged.
