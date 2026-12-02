# SDK coverage and production gate

Status: **incomplete; full SDK replacement must not be deployed** (per-family coverage of 2026-11-27 at the end).

See [open-source interoperability research](SDK_OPEN_SOURCE_RESEARCH.md) for the
24 October review of additional public protocol implementations and their limits.

The owner requires current application features, additional camera-supported
features, and the entire official SDK, including currently unused interfaces.
The reference is HCNetSDK V6.1.9.4 build20220412, Windows x64; this is not a claim
to cover all SDK releases or platforms.

The local reference DLL exports 815 NET_DVR functions and 31 other symbols.
A comment/preprocessor-aware rescan of the matching header finds 816 NET_DVR
function declarations plus three other official interfaces, and 2,000 distinct
GET/SET identifiers. The earlier908-name regex count included macros/comments;
the earlier1,999-command count missed a mixed-case identifier. Conditional
declarations and DLL exports differ. These corrected name counts do not add coverage.
These counts are an inventory, not implemented-feature or verified-coverage counts.
Generic configuration functions contain many operations: supporting six parameter
groups does not establish parity for the complete GetDVRConfig/SetDVRConfig APIs.

`sdk-api-inventory.json` records each exported NET_DVR name and each GET/SET
identifier with an explicit audit status. Thirteen exported APIs have a partial
semantic equivalent for existing camera workflows; none is claimed to reproduce
the entire official API contract. The vendor header, DLL and manual are not copied
into this repository. Category hints are automatic and require manual review.

| Area | Current implementation/evidence | Remaining verification |
| --- | --- | --- |
| Live video | Existing RTSP/MediaMTX/browser path, without camera SDK | Full SDK preview/callback/mode semantics remain outside the existing path |
| microSD search/download | Native Python, complete closed samples decoded, both C90 lenses tested | All official SDK search/playback modes and errors remain to be mapped |
| PTZ, stop, presets | Existing ONVIF subset retained | Patrol and other declared PTZ capabilities require implementation and physical checks |
| Image/night vision, OSD, motion, encoding, SD schedules | Native reads compared with the SDK on C6N/H8c/C90 (recording: C6N/H8c); guarded per-group writes; native by default for image (first lens), encoding, speaker and recording since 2026-11-27, OSD and motion on the SDK (see "Nativo predefinito"); one physical change/restore per group on one camera passed on 2026-11-27 (see "Prova fisica 2026-11-27") | Other models per group, other fields, second lens, negative/missing ACKs and all other SDK configuration commands remain pending |
| Speaker volume | Native changes, rereads and exact byte restoration succeeded on all three model families | Private G.711 codecs and send-only loopback candidate now exist; AAC, receive/callback and physical talk remain pending |
| Additional device capabilities | Read-only responses declare audio talk, Wi-Fi, IPv6 and NTP on sampled devices | Declarations may overstate hardware; no operational availability or successful write is claimed |
| SDK-wide APIs and configuration commands | Full name/identifier inventory created | Functions not used by the application remain unimplemented or unaudited, including functions for other device families |

Since 2026-11-27 internal settings use the **native path by default for image (first
lens), encoding, speaker and recording**; OSD and motion still use the vendor SDK (see
"Nativo predefinito — 2026-11-27"). The choice is the code constant
`camera_control.NATIVE_DEFAULT_GROUPS`; an HTTP/worker request field cannot change it.
The private Python argument `camera_control.run(..., _native_settings=True/False)` forces
one path for the owner's test tools. The production server has not received this build.
The earlier native SD path remains deployed; that does not establish full SDK parity.

The native test build (before the production gate was reinstated) read all exposed
groups on C6N/H8c/C90 without vendor DLLs, saved/restored speaker volume, and
downloaded/decoded a closed recording and compatible preview. These are sample
checks, not certification of every field or the entire SDK. Normal packages kept
the SDK-backed settings default until the owner's per-group decision of 2026-11-27;
OSD and motion keep it.

For each interface/command, record supported inputs, outputs, modes, errors,
callback behavior, permissions, cancellation and required device family. A missing
reply or timeout is unverified, not proof of an unsupported function. APIs for
other device families remain pending until their implementation and validation
are available; absence on the current cameras does not count as SDK-wide completion.

Sources: [official capability API](https://open.hikvision.com/hardware/definitions/NET_DVR_GetDeviceAbility.html),
[official integration capability overview](https://tpp.hikvision.com/tpp/OpenCapabilities).
The additional-capabilities snapshot contains only anonymous sample labels,
node names and explicitly allowlisted capability flags, never camera credentials,
addresses or current network configuration.

## NTP and additional capabilities candidate — 2026-10-23

`camera_native_settings.Settings.network()` exposes the private native network
candidate for owner-run checks. It is not called by the production controller or
an HTTP route. `Network.ntp()` reads NTP configuration. `Network.save_ntp()` has
revision/preflight checks, partial updates for server, interval, enable and port,
one SET attempt, acknowledgement validation and reread/normalization reporting.
Timezone and reserved bytes remain unchanged. Its **physical writes are not yet
verified and the feature is not enabled in production**.

The owner-selected first camera was tested before three additional samples.
All four native 80-byte NTP reads matched the reference SDK after converting the
two 16-bit network-order fields. For each sample, all four writable fields were
independently serialized through the SDK and compared with the candidate payload.
Every SET was blocked before the camera; clocks and synchronization were not
changed. See `native-network-audit.json`. This is read/serializer evidence, not a
successful hardware write or complete GetDVRConfig/SetDVRConfig implementation.

`Network.capabilities()` queries the allowlisted basic, network, PTZ, recording,
event and analytics XML capability families. It returns node names and a small
allowlist of numeric/boolean declarations, excluding configuration values. It
rejects declarations/DTD, malformed XML, unexpected roots and oversized results.
Missing or unavailable capability replies stay unverified, and network failures
remain errors. Declared audio talk, Wi-Fi, IPv6 or patrol support does not make
those operational functions implemented. Twelve isolated tests cover the new
codec, transport, conflicts, uncertain writes, capability parsing and no SDK load.

Reference: [official network configuration GET table](https://open.hikvision.com/hardware/definitions/NET_DVR_GetDVRConfig_NETWORK.html),
[official network configuration SET table](https://open.hikvision.com/hardware/definitions/NET_DVR_SetDVRConfig_NETWORK.html).

## Private PTZ and JPEG candidates — 2026-10-23

`Settings.ptz()` is **read-only by default**. Experimental actuation requires
the explicit private Python argument `_allow_motion=True`; no HTTP request can
select this adapter. Emergency stop stays available without enabling experimental
movement and uses a separate bounded socket, independent of cancellation/expiry
of the initiating operation. Only stop is retried; movement is never retried.
Production controls remain on their existing ONVIF path and settings keep the SDK.

The candidate implements codecs/transport for SDK-style movement with/without
speed, stop, presets, cruise configuration, bounded cruise/track execution and
legacy position reads/SET. Across four samples, starting with the owner-selected
first camera, **1,396 blocked serializer calls** matched the SDK wire payloads for
six API/command families. Reads matched the reference eight-byte position data.
Multi-lens absolute SET is rejected because the legacy wire format has no channel
field. This does not establish complete SDK API equivalence or physical support.

The first camera rejected legacy SDK stop commands, and the native adapter also
received a rejection. Legacy position SET returned an acknowledgement without
observed movement, while legacy position read stayed unchanged during actual
ONVIF motion. ONVIF preset creation/listing/deletion worked but recall did not
produce observed movement, including with an explicit speed. The temporary test
preset was removed and all three original entries were preserved. Framing was
restored approximately using visual feedback; exact original framing was not
verified. Consequently none of these legacy movement/preset/patrol candidates is
enabled in production or advertised as operationally verified.

`camera_snapshot.capture(row, lens)` / `Settings.snapshot(lens)` return a fully
decoded JPEG in memory without loading the SDK. ONVIF media profiles are grouped
by VideoSource, including fixed cameras without PTZConfiguration; substreams do
not count as extra lenses. HTTP is pinned to the authorized camera and port,
rejects URL userinfo/redirects/proxies, uses Digest authentication, bounds image
bytes/pixels and does not save files. Valid JPEGs were obtained for five requests
across the four samples, including both C90 source profiles with distinct snapshot
URIs. Camera-default resolution/quality only; no full SDK JPEG contract claimed.

`ptz-snapshot-audit.json` separates serializer evidence, JPEG acquisition and
physical failures. Fifteen PTZ tests and ten snapshot tests use only synthetic
devices. A timeout is not classified as unsupported; the C90 reference login and
snapshot reads succeeded after read-only retries with a suitable timeout.

Sources: [official movement API](https://open.hikvision.com/hardware/definitions/NET_DVR_PTZControlWithSpeed_Other.html),
[preset API](https://open.hikvision.com/hardware/definitions/NET_DVR_PTZPreset_Other.html),
[cruise API](https://open.hikvision.com/hardware/definitions/NET_DVR_PTZCruise_Other.html),
[BCD position structure](https://open.hikvision.com/hardware/structures/NET_DVR_PTZPOS.html).

## Read-only device and SD diagnostics candidate — 2026-10-23

`Settings.diagnostics()` returns a private GET-only adapter. It has no HTTP route,
write/format/reboot operation or motor/preset command. Production settings still
use the SDK. Physical experiments must not move a camera without an independently
verified procedure that restores the exact original framing. No movement or
configuration write was sent during this diagnostic batch.

The owner-selected first camera was checked before three further samples.
`device_info()` reads the modern device configuration GET and returns model,
firmware/reference codes and channel/disk counts. Ten selected fields matched the
SDK on all four samples. DSP build-date, support flag and device type/class
normalizations performed by the SDK remain unmapped; raw wire codes carry explicit
`_wire_code` names and the result lists the missing normalizations. Names and
serial numbers are excluded. Legacy device configuration GET was rejected by the
reference on these samples and is not advertised as implemented.

`disks()` reads disk count, number, reported capacity/free space, type, group,
recycling code, storage flags and picture quota fields. All 4,760 reply bytes
matched the SDK on four samples after converting mapped integer fields. Only
reported entries are returned; unknown enums remain unknown. Reported MB are not
silently converted to another unit. Disk configuration and work-state status
numbers have different meanings and use separate tables.

`work_state()` currently decodes only the 400-byte device/disk prefix of the
11,704-byte response: device status and 33 disk slots. The entire prefix matched
the reference on two samples, including the first. Zero slots do not establish a
present/healthy disk; presence must be checked against the disk configuration.
Channels, client addresses, alarms and audio remain unmapped. The other two
samples returned reference error 43 and native reads were not verified (including
a network timeout); these are not classified as globally unsupported. Legacy
work-state GET was also rejected by the reference on the four samples.

See `native-diagnostics-audit.json`. Twelve synthetic tests check field decoding,
identity exclusion, malformed sizes/counts, distinct enums, unknown codes,
GET-only command rejection, network/cancellation propagation and no SDK load.
No raw device replies or recordings are committed. This is sample/subset evidence,
not full SDK contract equivalence. The production executable and SDK stay intact.

Sources: [official work-state API](https://open.hikvision.com/hardware/definitions/NET_DVR_GetDVRWorkState_V30.html),
[work-state structure](https://open.hikvision.com/hardware/structures/NET_DVR_WORKSTATE_V30.html),
[device V40 structure](https://open.hikvision.com/hardware/structures/NET_DVR_DEVICECFG_V40.html).

## Extended diagnostics and Wi-Fi reads — 2026-10-24

The previous prefix-only work-state limitation is superseded by the private
candidate in `camera_native_diagnostics.py`. The two verified reply sizes are
11,704 bytes (six client address slots per channel) and 14,776 bytes (eight slots).
The SDK V30 parser rejects the larger layout with error 43 even though the camera
returned a valid successful reply. The native parser handles both layouts without
dropping the extra two slots. It decodes device/disk state, 64 channel slots,
recording/signal/hardware codes, bitrate and client counts, IPv4/IPv6 addresses,
160 alarm-input and 96 alarm-output slots, local display and two audio codes.
Reserved bytes remain unmapped. Zero/sentinel channel IDs do not prove an active
channel. Client addresses are masked unless explicitly requested by a private
Python caller; no HTTP route has been introduced.

Starting on the owner-selected first camera, mapped fields matched the reference
parser on four samples. For the two larger replies, comparison uses a six-slot
projection **only inside the reference test harness** because the old SDK cannot
parse all eight. The native output keeps eight, and synthetic tests cover both
extra address slots. This does not constitute independent SDK verification of
the extra slots or full API contract equivalence. An additional inventory check
records availability separately; intermittent rejections/timeouts stay unverified.
See the dated completion section of `native-diagnostics-audit.json`.

Device information now has readable firmware versions and validated ISO build
dates. DSP build codes are normalized for the verified relative-year layout;
invalid/unknown dates remain unknown rather than being displayed as valid dates.
Original wire codes remain available. Device class/type and support-flag SDK
normalizations are still incomplete. Eighteen isolated diagnostics tests cover
both work-state layouts, extra slots, redaction, enums, dates and GET-only access.

`Diagnostics.wifi()` returns the new private `camera_native_wifi.Wifi` adapter.
It supports scan, selected non-secret profile information and connection status.
Four samples, beginning with the first camera, matched the SDK scan data and
status data after byte-order/size conversion and selected profile fields.
Profile replies contain key material: raw replies are never returned or logged.
The status format starts with a little-endian version, while its error code is
network order. A local synthetic reference test verified a nonzero error code.
Eight isolated tests cover duplicate SSIDs, signal units, identity collisions,
key exclusion, malformed replies, command families and rejection before sending.

Duplicate SSIDs are preserved as distinct scan entries with channel and signal
percentage, not deduplicated by display name. Scan indices are not stable AP
identities. The verified legacy scan/profile APIs do not expose a target BSSID;
the camera interface MAC is not an AP selector. `native-wifi-audit.json` records
the request for configurable periodic roaming, but **automatic switching and its
configuration/timer are not implemented or activated**. The owner reports mixed
Deco/Ubiquiti infrastructure with Ubiquiti managed only through its mobile app.
A verified AP-selection path is still required. No radio toggle, camera reboot,
SSID change, reconnect or motor/preset command was sent during these tests.

Production settings keep the SDK and existing ONVIF path. These additions remain
private candidates; complete SDK equivalence remains zero.

References: [official error table](https://open.hikvision.com/hardware/definitions/NET_DVR_GetErrorMsg.html),
[channel-state fields](https://open.hikvision.com/hardware/structures/NET_DVR_CHANNELSTATE_V30.html),
[Wi-Fi configuration](https://open.hikvision.com/hardware/structures/NET_DVR_WIFI_CFG_EX.html).

## Network configuration reads and inventory follow-up — 2026-10-24

`Network.configuration()` adds a private GET-only network read. The verified
492-byte camera reply maps selected `NET_DVR_GET_NETCFG_V30` fields: two interface
slots, service ports, MTU, DHCP, IPv6 mode, HTTP/alarm ports, discovery/DNS codes
and PPPoE enable status. Unknown enum values remain unknown. IP addresses, MAC
addresses and resolver identity are masked by default; private callers must
explicitly request addresses. PPPoE username/password bytes are never returned,
even with that opt-in. Raw replies are not logged or persisted.

The first camera was checked before another model. All exposed fields matched
the reference SDK on two physical samples. Another 128 generated responses with
varying IPv4/IPv6 addresses, ports, MTU and unknown codes matched the SDK parser;
the proxy supplied these responses locally and forwarded zero network GETs to a
camera during that synthetic batch. Native reads without loading the SDK also
succeeded on four samples. Eight new isolated tests cover byte order, both slots,
redaction, credential exclusion, malformed replies, privacy validation before
network access and error propagation. See `native-network-audit.json`.

This is a selected read subset, not complete V30/V50 ABI compatibility. Reserved
bytes and resolver-port normalization remain unmapped. Two format slots do not
prove that two physical ports exist. No DHCP, IPv6, network, NTP or Wi-Fi change
was sent; no camera stream, recording, motor or preset operation was opened by
this batch. There is no network SET method or new HTTP route. Production settings
continue to select the SDK; full SDK API equivalence remains zero.

The two previously unverified inventory samples now returned all three native
device/disk/work-state reads, including the eight-client-slot work-state layout.
Their earlier failures remain classified as intermittent/unverified results,
not proof that those diagnostics are unsupported. This follow-up establishes
read availability, not a fresh full reference comparison of every SDK field.
See `native-diagnostics-audit.json`.

Reference: [official network V30 structure](https://open.hikvision.com/hardware/structures/NET_DVR_NETCFG_V30.html),
[official network configuration GET table](https://open.hikvision.com/hardware/definitions/NET_DVR_GetDVRConfig_NETWORK.html).

## Settings validation and private audio candidates — 2026-10-24

The private settings adapter now rejects failed GET status, unexpected reply
command words, stale/cross-group revisions, failed-refresh cache reuse and
uncertain SET acknowledgements. A SET attempt invalidates the cached revision;
it is never silently retried. Capability XML must have the expected root and
bounded size. The second response word varies with content and is not treated
as a fixed reply family. No new production or HTTP adapter selection is enabled.

All six exposed settings families have synthetic change/readback/restore and
normalization tests. Across 48 synthetic fixtures, 648 exposed-field mutations
matched the reference SDK's changed-byte destinations; all 696 SET calls,
including baselines, were intercepted before the camera. The SDK clears or
normalizes some unexposed bytes; the candidate of that date deliberately preserved
original unknown bytes (superseded on 2026-11-27: writes now use the per-group SDK
serializers and refuse unmeasured profiles). This is not whole-payload or full API equivalence. Preliminary
reads were performed on the owner's first camera only; field-by-field physical
writes and exact restoration remain pending. See `native-settings-audit.json`.

`camera_native_audio.py` adds private G.711 A-law/mu-law PCM16 codecs and bounded
incremental framing. Both encoders matched all 65,536 PCM16 values per law; both
decoders matched all 256 codewords per law against the Windows x64 reference.
The measured x64 codec frame is 640 PCM bytes to 320 G.711 bytes. Voice transport
uses a different 160-byte G.711 packet; these sizes are not interchangeable.
No ABI/handle-contract equivalence or cross-version/platform support is claimed.

`camera_native_voice.py` adds an explicit compression GET and a private send-only
G.711 forwarding candidate with transmission disabled by default. The native GET
on the owner's first camera matched selected genuine SDK fields: AAC, 16 kHz.
Consequently the G.711 sender rejects that camera's current configuration.
The reference SDK returned success with fabricated G.722 defaults after a denied
compression GET in the harness; the native candidate fails the read explicitly.
It never changes the camera's codec to make a test succeed.

Four starts, twelve G.711 data packets and four SDK stop calls were compared on
a completely synthetic loopback device, without any camera authentication or
speaker output during that comparison. SDK stop produced TCP reset without an
extra application command; the candidate releases its socket, with no claim of
exact TCP stop/error/callback equivalence. No physical start or audio data was
sent to the owner's cameras. See `native-audio-audit.json`.

AAC and remaining codecs, receive/callback, pacing, browser microphone/speaker
integration and actual camera talk operation remain missing or unverified.
Internal settings still use the official SDK in production. The complete
official SDK replacement remains incomplete and must not be enabled.

## Pure network SET preparation candidate — 2026-10-24

`patch_network(raw, expected_revision, changes)` prepares 23 selected network
fields locally: ports, MTU, DHCP, IPv6/discovery/DNS mode codes and selected
addresses/masks. The complete original reply revision is required. Unknown bytes,
including existing PPPoE credentials, are preserved without decoding or editing
them. The private returned payload can therefore contain original secret bytes;
it must never be logged, exported or committed for an actual camera.

On 64 synthetic replies, all 1,472 selected-field mutations matched the reference
SDK's final changed-byte destinations. All 1,560 SET requests were refused by a
fully local synthetic device; no camera authentication or network change was
performed. Nine new isolated tests cover bounds, revision, malformed input,
credential-field exclusion, opaque-byte preservation and absence of I/O.
See `native-network-preparation-audit.json`.

There is no new network SET transport, save method or HTTP route. Physical
acceptance, normalization, reconnection and exact restoration remain unverified.
This candidate is source-only evidence, not a production SDK replacement.

## Private AAC framing and finite clip codec — 2026-10-24

`camera_native_aac.py` validates the supported ADTS header shape and implements
AAC send packets plus an incremental receive parser. SDK loopback comparison
with fully synthetic authentication matched 34 sent packets and 34 received
callbacks across two channels, including fragmented socket input. The receive
header contains a length including its eight-byte prefix and a flag; it differs
from the four-byte send length. No actual camera audio packet was sent or played.

`camera_native_aac_codec.py` converts finite PCM16 clips to/from AAC using the
owner-supplied local FFmpeg executable with pipes, no device or media file I/O.
Seventeen tests include two real synthetic FFmpeg roundtrips. Decode requires
exactly 1024 mono samples per supported frame. Priming/padding remain explicit;
no persistent low-latency encoder, pacing, gapless timing or browser talk exists.
The parser checks an LC ADTS header, not hidden SBR/PS payload extensions. Input,
frame counts, timeout and accepted result sizes are bounded; process peak RAM
and stdout capture during execution are not strictly capped by this wrapper.

These are private source candidates only. Existing G.711 forwarding still
rejects the first camera's AAC configuration; no controller, worker or HTTP
route enables AAC. Physical acknowledgement, audio output and receive operation
remain unverified. The official SDK remains in production. See
`native-aac-audit.json`; no whole-SDK or AAC C ABI equivalence is claimed.


## Private STDXML services read — 2026-10-24

`camera_native_stdxml.py` implements a private, named `services` GET for
`/ISAPI/EZVIZ/IPC/System/servicesSwitch?format=json` through command `0x117000`.
It accepts no arbitrary URL, body or method and adds no HTTP/worker route or
automatic adapter selection. The official SDK stays the production default.

The original serializer matches the reference SDK against a fully synthetic
device. Six initial response modes and four descriptor variants established
that SDK TRUE alone does not prove application success or valid prefix lengths:
the reference accepts a nonempty ISAPI statusCode4 error. The candidate rejects
that error and requires a positive bounded services schema, exact frame length,
wire status, little-endian descriptor length, reserved zero and format one.
The all-zero descriptor is available only through an explicit parser fixture
option; runtime `read()` never selects it. Unknown layouts fail closed.

The owner-selected first camera was checked with two SDK-proxy GETs (metadata only), followed
by one native GET without HCNetSDK/HCCore loaded. The initial zero-prefix
hypothesis was rejected by the physical reply; the verified sample descriptor
is little-endian (body length, zero, one). The native read succeeded with all
three sockets closed and the session released. No configuration, network,
clock, audio or motor change was sent. Separate field reads established valid
schemas, not a persisted canonical SDK-versus-native DTO comparison. No other
model or endpoint is claimed verified.

Twenty-eight offline tests plus independent malformed-frame checks cover the
serializer, schema, exact bounds, cancellation and connect/last-chunk deadlines.
The command deadline applies before TCP connect without mutating the session.
No retry or fallback is attempted. See `native-stdxml-audit.json`.

Missing: general STDXML input/output ABI, XML endpoints, encryption, multipart,
request bodies, channel conversion, other methods/endpoints/models, all SDK
error/callback semantics and physical write/restore tests. This is a restricted
read subset, not full NET_DVR_STDXMLConfig parity. Full SDK API parity remains
zero and the complete replacement requirement remains unmet.

References: [official STDXML interface](https://open.hikvision.com/hardware/v2/%E6%8E%A5%E5%8F%A3%E5%AE%9A%E4%B9%89/NET_DVR_STDXMLConfig.html),
[official output contract](https://open.hikvision.com/hardware/structures/NET_DVR_XML_CONFIG_OUTPUT.html).


## Private STDXML device-information XML candidate — 2026-10-24

The named `device_info` GET adds a strict XML projection for
`/ISAPI/System/deviceInfo`. Only the documented Hikvision namespace/version,
flat known-child schema and bounded UTF-8 payload are accepted. DTD/entities,
comments, processing instructions, excess depth/nodes, duplicate or unexpected
fields and ResponseStatus errors fail closed. The DTO excludes device name,
serial, ID, MAC, contact and location. Only validated model/firmware/build and
two documented boolean declarations are exposed; no count fields are invented.

Synthetic official-SDK comparison matches the request and XML output. The SDK
returns TRUE for the tested XML error response; the candidate rejects it.
44 offline tests include the unchanged services/transport tests and 16 XML tests.
Two first-camera owner GETs returned a header-only wire rejection, status13,
without XML. This wire code is unmapped, not an SDK GetLastError13 mapping or a
general unsupported-device verdict. The parser was not relaxed. XML device_info
is a synthetic-verified candidate with a recorded field rejection, not an
operational feature verified on these cameras. The earlier services GET has
separate positive field evidence. Both tests closed all sockets/session and
loaded no vendor SDK. No HTTP/worker route or production SDK selection changed.
See `native-stdxml-device-info-audit.json` for evidence and remaining limits.


### Private by-name download OPEN serializer

`camera_native_download_name.request` prepares command `0x30101` with an exact
ASCII filename tail, without NUL or fixed padding. Seven wholly synthetic
`NET_DVR_GetFileByName` reference calls serialized lengths1/13/31/32/33/63/64;
the candidate intentionally accepts only safe1..32-byte tokens matching the
current native catalog field width. Every SDK OPEN was blocked before ACK/media.
Nine pure tests cover exact fixtures, boundaries, unsafe names and absence of
I/O. This is serializer evidence only: no successful handle, physical catalog
compatibility, transfer, completeness, resume/range, speed improvement or full
SDK API equivalence is claimed. Current `0x30102` time-based download, quota and
SDK production selection remain unchanged. No HTTP/worker gate exposes this
private candidate. Resume may involve other controls/APIs; none is inferred from
the tested name-only call.


The private by-name helper now recognizes two exact synthetic OPEN ACK
profiles:16-byte positive header `(16,0x29000000,1,0)`, and44-byte rejection
`(44,0x3a000000,18,0)` with24zero bytes plus network-order40. The positive
reference created an SDK handle and zero-input START serialized as0x30103 plus
fourzero bytes; the negative reference created no handle and reported SDKerror5.
StopGetFile succeeded without another application packet and the fake peer
observed reset10054. The candidate therefore implements no STOP serializer or
transport lifecycle. Fifteen pure tests cover profiles, word/payload mutations,
START and the prior filename subset. No real camera, media, EOF, resume/range or
complete SDK API parity was verified; production0x30102 and SDK default remain
unchanged. Unknown replies fail closed without busy/retry/error-code mapping.


## Private verified SD composition — 2026-10-25

The source-only `camera_native_sd_by_time` and `camera_native_sd_by_name`
adapters add strict validation and preservation of **received** A/V content.
They have no HTTP/worker selector and are not selected by ordinary recovery.
The original interval provider, identifiers, lens mapping, clock handling,
maximum-five-second transport tail, duration tolerance and default stream maps
remain unchanged. The official SDK remains the internal-settings default.

Both adapters require an authorized caller, continuous access/cancellation
checks and an exclusive SD transfer window. They reuse the native transport,
retain all admitted H264/HEVC video and mono/stereo AAC tracks, fully decode raw
and output streams and compare decoded per-stream hashes. Unsupported/lost
tracks are rejected. FFmpeg diagnostics, output, memory and execution time are
bounded. H264/AAC synthetic fixtures were verified; admission of HEVC is not a
claim of model-specific verification.

Initial and final output validation use a Windows READ seal denying writes and
deletion. File identity, hash and size must remain unchanged through a same-file
handle upgrade and no-overwrite publication. Regression tests reproduce changes
between validation and publication, including same-size/same-identity changes.
Cleanup preserves unrelated replacement files. This requires an additional full
output decode/hash pass: no speed improvement is claimed and defaults do not opt in.

An explicit protocol end or SDK progress100 does **not** prove complete media.
Synthetic SDK tests returned100 for truncated media; duration/full-decode checks
reject the tested cases. A valid duration and successful decoding still cannot
prove that frames already absent at the source were captured. Post-end bytes,
all SDK modes/errors/callbacks, physical transfers on the first owner camera and
other models, and long high-resolution resource costs remain unverified.
Existing short production downloads are not repaired or retried by this private
source integration. No service restart, configuration change or SDK replacement
is part of it. See `native-sd-validation-audit.json` for the bounded evidence.


## Additional private GET read profiles — 2026-10-25

Five source-only readers reuse the existing Settings transport and UI codecs:
speaker volume, recording schedules, encoding, OSD/motion/privacy and image/night
parameters. They add strict response versions and SDK-observed read normalization
for selected previously unmapped fields. Their normalized buffers are **not SET
payloads**; at that date the preserved-wire write path was unchanged (removed on
2026-11-27 in favour of the guarded per-group applies). No public
route or worker flag selects these readers and no physical setting is changed.

Sixty-six portable fake-device tests cover bounds, byte-order/version handling,
privacy exclusions and read-only transport. Prior bounded SDK synthetic comparisons
and owner-camera reads remain separately scoped evidence, not complete API/ABI or
all-model compatibility. Eight existing production failures are categorical
`incomplete_transfer`; they are not diagnosed as short duration by this work.
No recording is recovered by these GET profiles. See
`native-settings-read-audit.json`; the official production SDK remains selected.


## Internal SD failure attribution — 2026-10-25

Native/provider/worker error conversions now retain only strict enum/numeric
failure metadata and the existing duration-validation data. Diagnostics are
best effort: failed metadata getters/copies or diagnostic logging cannot replace
the original error, interrupt cleanup or prevent the existing failure ledger.
New diagnostic lines join an archive failure through numeric cycle/case tokens
scoped to one gateway process. No native filename, camera identity, exact event
time, credential, arbitrary error text or raw response enters the new payload.

Wire requests, parsers, completion/duration/quota/retry rules and official SDK
selection remain unchanged. This enables future failure attribution after a
separately verified deployment; it neither diagnoses nor recovers the eight old
`incomplete_transfer` cases. See `sd-diagnostic-attribution-audit.json`.


## Private audio-input configuration GET — 2026-10-25

`camera_native_audioinput.AudioInputReader` reads the strict8-byte GET3201
profile: microphone/line mode, configured volume and noise-filter codes. It
preserves unknown codes and excludes reserved data; no capture, sound, SET,
public route or worker activation is added. The authenticated request family
was derived from a pinned SDK synthetic peer rather than guessed.

Ten portable fake tests and eight synthetic SDK ABI comparisons passed. One
bounded GET on the first owner camera returned status1/returned0/eight bytes
and parsed successfully; raw replies and configured values were not retained.
This is not microphone-capture verification, a real-SDK field comparison,
all-model coverage or complete API parity. Official SDK selection and the eight
unresolved `incomplete_transfer` records remain unchanged. See
`native-audioinput-audit.json` for the explicit limits and primary references.


## Private image-input effect GET — 2026-10-25

The private GET1286 reader implements the strict248-byte profile for a mode and
six image-effect DWORD codes. Ten portable tests include eight pinned-SDK
whole-ABI digest comparisons. Unknown values remain unchanged;218reserved bytes
are normalized to zero as observed from the reference SDK. Such GET buffers are
never SET templates. Custom parameter applicability is reported separately from
effective picture values. No saving, actuation, public route or worker selection
is added. Official SDK production behavior remains unchanged.

This is a bounded partial API implementation, not full SDK replacement or
all-model verification. See `native-videoeffect-audit.json` for limits.


## Real image-parameter read comparisons — 2026-10-26

The private GET1067 image-parameter read and SDK-view normalization now match
the original SDK byte-for-byte on one owned C6N, H8c and C90 sample each. Each
comparison used one SDK GET followed by one native GET: all152bytes,75documented
field extents and10reserved ranges matched. Configured values, raw replies and
device fingerprints were not retained. See `native-ccdparamcfg-field-audit.json`.

This proves these default-profile snapshots, not all firmware, error paths,
physical image/IR/light effects or explicit second-lens selection. GET1067 does
not serialize a channel selector. No production selection, write, HTTP route or
worker activation changed; the original SDK remains selected.


## Private audio-input SET protocol building blocks — 2026-10-26

Two pure private modules serialize the measured SET3202 request and normalize
bounded completion evidence from the pinned SDK. At that date no sender existed;
since 2026-11-26 a guarded private apply exists (see the 2026-11-27 section). It is
not exposed by `camera_control`; no HTTP route, worker selector, camera write or sound is enabled.
Seventeen portable regressions use only generated synthetic data. A separate
owned TCP exercise matched ten SDK reference outcomes while SDK loading and
non-loopback destinations were blocked in root verification; that runner is
not part of the runtime package.

SDK error9 alone cannot distinguish a complete negative ACK from truncated or
missing reception. The normalizer retains the actual completion evidence and
does not impose a checksum on the opaque second DWORD. Error10 mapping is scoped
to the measured1000ms receive context. These are partial protocol building blocks,
not hardware application, authenticated-header or full SDK equivalence. The
original SDK remains selected. See `native-audioinput-set-audit.json`.


## Real record and audio-input GET comparisons — 2026-10-26

Record configuration GET1004 matches the original SDK across all508 normalized
bytes on one C6N and one H8c sample:141 field extents and64 reserved ranges each.
On the C90 sample, that SDK API returned error23; a separate native configuration
read returned status13 with no payload. This supplies no comparable configuration
and says nothing about whether that camera records or its SD videos are readable.

Audio-input GET3201 matches all8 normalized bytes on one installed C6N, H8c and
C90 sample each, including three fields and five reserved bytes. These are
read-only default-first-channel comparisons, not explicit second-lens selection,
microphone capture, hardware effects or full SDK contract verification. No values,
credentials or reply bytes are retained. See `native-recordcfg-field-audit.json`
and `native-audioinput-field-audit.json`. The original SDK remains in production.


## Real speaker-volume configuration GET comparisons — 2026-10-26

GET3237 and native0x113026 match the original SDK across all68 normalized bytes
on one installed C6N, H8c and C90 sample each. An independent raw byte comparison
also confirms the configured volume field, and63 reserved bytes match and are
zero. The wire WORD68 and SDK DWORD68 layouts were checked separately.
These are default-first-channel read-only samples. No sound, volume write,
speaker availability, explicit second lens or complete SDK contract is verified.
See `native-audioout-volume-field-audit.json`. Official SDK selection is unchanged.


## Real compression configuration GET comparisons — 2026-10-26

GET1040 matches the original SDK across all116 normalized bytes on one installed
C6N, H8c and C90 sample each. Each comparison also checks81 fields directly from
wire bytes against SDK bytes,16 flags and5 reserved ranges. Four28-byte records
are compared; the second remains reserved and does not prove an active stream.
No bitrate, codec, resolution or frame-rate values are retained. No configuration
write, encoding effect, capture, explicit second lens or media completeness is
verified. See `native-compresscfg-field-audit.json`; production keeps the SDK.


## Private speaker-volume SET protocol components — 2026-10-26

Two pure modules encode the measured SET3238 request and normalize only bounded
completion evidence. Twelve pinned SDK synthetic cases underpin the protocol;
ten emitted requests/completions were exercised separately through an owned TCP
peer. Root reproduced twelve guarded TCP regressions and nine pure regressions.
At that date no sender existed; the guarded apply added on 2026-11-26 is now hooked
behind the private gate (see the 2026-11-27 section). No SDK DLL, owned runner, public
route or worker selector is added. Only the two observed size tuples receive SDK17;
unknown combinations fail as local policy errors without invented SDK mappings.

These are partial, offline protocol components. Full authenticated-header,
session, persistence, speaker effect and complete SDK equivalence remain
unverified. The original SDK remains selected, with no production deployment.
See `native-audioout-volume-set-audit.json`.


## Picture configuration: installed-model read comparison (26 October2026)

The private GET1002 reader matches the original SDK across the entire7752-byte
ABI for one C6N, H8c and C90 sample each, starting with Mostra. Each pair also
matches16 scalar extents,18 substructure extents,16 direct wire/SDK scalar
comparisons and20 direct private-group comparisons. Values/names/grids/regions
stay in RAM; reports retain flags only. This is default first-channel read proof,
not capture, OSD/privacy/motion/alarm effects, explicit lens2 or fullSDK parity.
See native-piccfg-field-audit.json. The GET-normalized ABI is never a SET payload.

## Compression SET1041: private pure protocol components (26 October2026)

Two modules encode the measured116-byte input/request and normalize the measured
ACK/EOF subset. An independent original-SDK loopback reference covers12 profiles
(7 positive,5 negative); root reproduced10 pure regressions with all socket/SDK
dispatch denied and12 tests through owned TCP listeners with SDK loaders denied.
The original SDK oracle was not repeated. Role-specific stream mapping and
reservedFF differ from GET normalization. Capacity115 was accepted only with
an actual116-byte allocation; SDK17 is mapped only for observed115/116.
The no-ACK peer2s case ended by EOF/SDK9; no SDK10 timeout is claimed. Unmeasured
profiles remain explicit local failures. At that date no sender existed; a guarded
apply (private `_allow_write=True`, checked before argument access) now exists and is
hooked behind `_native_settings=True` (see the 2026-11-27 section). No camera writes,
bitrate/FPS/codec effects, authenticated session/header equivalence, HTTP/worker
opt-in or production replacement. See native-compresscfg-set-audit.json. Full function contract remains
incomplete and the official SDK remains selected in production.


## Picture SET1003 and CCD SET1068: reviewed pure subsets (26 October2026)

Four private modules build the measured requests and normalize only observed
completions. The reference is12 original-SDK synthetic profiles per command,
not an inverse of either GET view. The independent pure reference tests and
owned-loopback TCP checks do not load the vendor SDK or contact a camera.
The local TCP benches and original-SDK probe scripts remain outside the package.

SET1003 supports only a sparse7752-byte ABI subset packed into1968 wire bytes.
The single OSD837/1110 to704/576 observation is not a general clamp formula.
Root review narrowed ACK payload handling to the exact measured7F and zero-tail
forms rather than classifying unmeasured payload bytes. One original SDK OSD
profile reported the aggregate input+canary check false; no separate canary or
post-call buffer was saved. Input mutation and all-canary integrity are UNKNOWN,
not a diagnosed SDK bug or a solved compatibility contract.

SET1068 preserves the observed152-byte mapping with11 DWORD conversions and
10 zeroed reserved bytes. Channels-1/0/1/64 are byte observations, not lens proof.
The pure completion fixture retains the historical no-ACK/hold2s/EOF result,
but the owned sender cannot infer that provenance from elapsed time and leaves
empty EOF unclassified. No general timeout or invented SDK error mapping exists.

At that date physical apply always raised before argument access; since 2026-11-26
both commands have a guarded apply, hooked behind `_native_settings=True` on
2026-11-27 (see that section). Hardware effects,
authentication/session/header equivalence, full field/size/error contracts and
complete SDK parity remain unverified. Production still uses the official SDK;
there is no new HTTP/worker selector, frozen build, deployment or camera write.
See native-piccfg-set-audit.json and native-ccdparamcfg-set-audit.json.


## Native settings writes hooked behind the private gate — 2026-11-27

### Native and hooked now

`camera_control.run(..., _native_settings=True)` opens
`camera_native_control_session.session`: native login/logout with the SDK path's
messages and retry classes (`camera_native_errors`), capability reads with the SDK
outcomes (`camera_native_ability`), logout even after the session deadline, and
release of the camera session when the login lens layout is refused. The optional
change of the lens-layout offsets (diff 3c of `integration/ability-errors-session.md`)
is **not** applied: it needs a physical offset comparison first.

`camera_native_settings.Settings.write_blob` routes every exposed group to its own
guarded apply; the earlier generic "patched GET blob" SET path is removed:

| Group | Apply | Command | Limits |
| --- | --- | --- | --- |
| image | `camera_native_ccdparamcfg_set.apply` | SET1068 | first lens only (GET1067 has no channel selector) |
| osd, motion | `camera_native_piccfg_set.apply` | SET1003 | channels 1-2; both cached revisions dropped after a SET |
| encoding | `camera_native_compresscfg_set.apply` | SET1041 | reads now return the SDK view of `camera_native_compresscfg_v30` |
| speaker volume | `camera_native_audioout_volume_set.apply` | SET3238 | GETs with nonzero reserved bytes are refused before sending |
| recording | `camera_native_recordcfg_set.apply` | SET1005 | no original-SDK SET1005 fixture captured yet |

Each apply checks the revision with a fresh GET, sends one measured SET, accepts only
measured ACK forms, rereads and restores at most once; nothing is retried. A SET sent
without a recognised positive ACK shows the SDK's fixed "rejected save" text. The
recording schedule now accepts a type outside 0,1,2,3,4,6,13 only where the slot
already holds it, so the native wire alias 9 stays editable and is never introduced.

The production default was unchanged at this point: `camera_control.run(row, request)` used the
SDK (superseded by "Nativo predefinito — 2026-11-27").
No HTTP route, worker request field or setting selects the native path;
`test_native_write_gate.py` checks imports, the private arguments, the only
`write_blob` caller (`save_group`), a fresh interpreter importing routes/workers and
the default run with request fields. All writes were exercised only against
loopback fake cameras and a fake SDK: no camera was contacted and no DLL was loaded.

### Physical ACK evidence reconciled

The native test build used before the 2026-10-23 gate changed, reread and restored
speaker volume on one C6N, H8c and C90. It accepted a reply whose second DWORD and
status were 1, read through `camera_native.Wire.frame`; size word, fourth DWORD and
payload were not checked and no reply bytes were retained. The form `(16, 1, 1, 0)`
without payload is a measured positive form of every guarded apply (second DWORD
opaque): the fake camera answers with exactly that form and all six groups pass a
change, reread and exact restore with it. A header-only reply with size word 0, a
nonzero fourth DWORD or a payload stay "uncertain" for lack of evidence. The applies
send the SDK serializer form (channel in header bytes 30:32, zeroed reserved and
opaque bytes); the October build left header bytes 24:32 zero.

### Still not verified physically

- Any SET of these exact requests on a camera, its ACK shape and the camera's
  normalization, persistence and visible effect, for every group and model.
- Authenticated header equivalence (the SDK fills bytes 24..29, the native session
  sends zero) and behaviour after a negative, truncated or missing ACK.
- Real capability XML of `CAMERAPARA`, `AudioVideoCompressInfo` and `VideoPicAbility`
  (fixtures are synthetic); wire status of an unsupported capability or channel.
- Login: wrong password and locked user replies, lens-layout offsets 53/54, session
  lifetime without keepalive and logout after expiry.
- Second lens (C90 lens 2, H8c if exposed): image is refused, the others are untested.
- Picture SET regions derived from the GET inverse (later schedule slots, motion
  outputs, tamper, privacy 2-4, OSD coordinates inside the range).
- Encoding: unmeasured stream-type codes, delayed application on the camera, codec and
  resolution changes that restart streams.
- Recording: original-SDK SET1005 bytes (`tools/recordcfg_sdk_capture.py`), alias 6/9
  handling by the SDK, C90 (GET1004 not answered), recording effect on the card.
- Speaker: this request form (bytes 2:4 zero, header channel), acoustic effect; the
  audio-input SET3202 apply exists but is not exposed by `camera_control`.

### Owner procedure for the physical check

Run it on a test PC with the source checkout, never on the production server, from a
Python console (never via HTTP), outside critical hours, one camera at a time: one
C6N, one H8c and one C90. Record only outcome classes, ACK shapes and flags in the
audits, never credentials, addresses, values or raw bytes.

1. Reads only, on every camera (C90 lens 1 and 2):
   `sdk = camera_control.run(row, {'action': 'read', 'lens': n})` and
   `nat = camera_control.run(row, {'action': 'read', 'lens': n}, _native_settings=True)`.
   The public groups must be equal apart from `revision`; `unavailable` and `errors`
   must match. For the three capability roots compare only node names.
2. One reversible write per group, in this order: speaker, image, osd, motion,
   recording, encoding (codec/resolution last, they restart streams; C90 recording
   is skipped because GET1004 is not answered):
   a. read with the native path and keep the revision;
   b. run the direct `apply` call of `docs/integration/<group>.md` with one small
      reversible change, to obtain `outcome['ack']` (the ACK shape);
   c. read again with the native path (new revision `r`) and restore the original
      value end to end through `camera_control.run(row, {'action': 'save', 'lens': n,
      'group': g, 'revision': r, 'changes': {key: original}}, _native_settings=True)`;
      it must report `verified`;
   d. read again with the SDK path: it must equal the reading of step 1.
3. Stop at the first "rejected save" text, uncertain outcome, unmeasured ACK shape or
   reread mismatch: read again before anything else, never repeat the SET by hand,
   and record the ACK shape so the contract can be extended from evidence.
4. Only after steps 1-3 pass on all three families can a separate decision make the
   native path the default for a group; that change is not part of this integration.


## Prova fisica 2026-11-27

Eseguita con autorizzazione del proprietario data in chat lo stesso giorno: una telecamera per
gruppo, obiettivo 1, una modifica di uno scalino e il ritorno, ripristino con l'SDK originale
solo se necessario, niente comandi distruttivi. Strumento: `tools/native_physical_check.py`
(fuori dal pacchetto, mai importato ne' eseguito dalla suite, la regola "nessuna telecamera nei
test" resta). Esiti senza valori, credenziali o indirizzi: `native-physical-check-2026-11-27.json`.

Procedura di ogni gruppo: lettura `camera_control.run` con SDK e nativo; backup dei byte SDK e
del filo fuori dal repository prima di scrivere; una `save` nativa come quella dell'interfaccia
(`_native_settings=True`); rilettura nativa e SDK; ripristino nativo; confronto dei byte SDK e
del filo con il backup; lettura SDK completa finale. L'ACK e' stato letto da un proxy del socket
installato solo nel processo dello strumento.

| Gruppo | Camera (modello, firmware) | Lettura = SDK | ACK SET (parole, dati) | Scrittura verificata | Ripristino | Byte finali = backup |
| --- | --- | --- | --- | --- | --- | --- |
| speaker (volume) | ezviz-…-203 (C6N, 5.3.9) | si' | SET3238 `(16,1,1,0)`, 0 | si' (nativo e SDK) | nativo | si' (SDK e filo) |
| image (luminosita') | ezviz-…-120 (C6N, 5.3.9) | si' | SET1068 `(16,1,1,0)`, 0 | si' | nativo | si' |
| motion (sensibilita') | plate-b (H8c, 5.3.8) | si' | SET1003 `(16,1,1,0)`, 0 | si' | nativo | si' |
| osd (giorno della settimana) | site-cam-3 (C90, 5.3.8) | si' | SET1003 `(16,1,1,0)`, 0 | si' | nativo | si' |
| encoding (bitrate secondario) | site-cam-5 (C90, 5.3.8) | si' | SET1041 `(16,1,1,0)`, 0 | si' (dopo la correzione) | nativo | si' |
| recording (pre-registrazione) | site-cam-6 (C6N, 5.3.8) | si' | SET1005 `(16,1,1,0)`, 0 | si' | nativo | si' |

In tutti i casi: nessun byte SDK cambiato fuori dal campo modificato, ripristino SDK mai usato,
lettura SDK completa finale identica a quella iniziale, camera raggiungibile dopo ogni gruppo.
Su tutte e sei le camere anche gli altri gruppi letti coincidevano tra SDK e nativo. La GET1004
della C6N ha risposto. La forma dell'ACK reale e' una sola, `(16, 1, 1, 0)` senza dati, gia'
tra le forme positive misurate di ogni apply: nessuna modifica al contratto. La camera ha
accettato l'intestazione nativa (byte 24..29 a zero, l'SDK vi mette il MAC locale).

Difetto trovato e corretto. Sulla C90 il record "registrazione evento" della GET1040 ha filo 0,
cioe' vista SDK 1, una coppia assente da `STREAM_MAPS` perche' mai misurata: la prima prova
encoding e' finita con un rifiuto locale prima dell'invio (nessun SET, camera invariata). Per
misurare l'SDK senza scrivere e' stata aggiunta l'azione `sdk-capture`: l'SDK fa login su un
relè `127.0.0.1` che inoltra alla camera solo login, logout e la GET del gruppo, e trattiene ogni
altro comando con un ACK sintetico. L'SDK serializza la vista evento 1 come filo 3 e la 126 come
126; le coppie gia' in tabella tornano identiche. `STREAM_MAPS` ora contiene `1:3` e `126:126`
per il record evento; test sintetico
`test_event_record_view1_uses_the_sdk_code_measured_on_a_real_camera`. La prova encoding e'
stata ripetuta una volta ed e' passata; la camera rilegge il codice di filo originale.

Con lo stesso relè, sulle configurazioni reali delle sei camere, la SET dell'SDK del blob letto
coincide con la SET nativa "senza modifiche" (coda dopo i 32 byte d'intestazione, canale e
lunghezza) per tutti e sei i comandi, compresa la SET1005 mai confrontata prima; il relè non ha
inoltrato nessuna scrittura. L'intestazione (byte 16..29) non e' confrontata.

Raccomandazione sul default, gruppo per gruppo (decisione separata, non presa qui):

- **speaker**: si', puo' diventare predefinito per il volume. Cambio, rilettura e ripristino
  esatto sulle tre famiglie a ottobre, oggi la forma esatta della richiesta su C6N con byte
  identici all'SDK. L'ingresso audio (SET3202) resta fuori: non e' esposto e non e' provato.
- **image**: quasi; prima una prova uguale su H8c e C90 (obiettivo 1). Il secondo obiettivo resta
  rifiutato localmente, per cui il default va limitato al primo.
- **osd** e **motion** (stessa SET1003): provati su C90 e H8c; manca la C6N e mancano i campi
  derivati dall'inverso della GET (griglia, fasce dopo la prima, privacy, coordinate). Default
  solo dopo una prova su C6N e una sui campi derivati.
- **encoding**: non ancora. Il difetto e' emerso solo sul campo: servono `sdk-capture` e una
  prova su C6N e H8c, senza risoluzione, codec o flusso principale finche' non sono provati.
- **recording**: non ancora. Prima prova reale e primo confronto SET1005 con l'SDK su una sola
  C6N; serve almeno la H8c (la C90 non risponde alla GET1004). `SDK_COMPARED` resta `False`
  finche' non esistono fixture SDK sintetiche (`tools/recordcfg_sdk_capture.py`, il cui peer di
  login l'SDK oggi rifiuta con errore 11).

Ancora non verificato fisicamente: secondo obiettivo, altri campi, altri modelli per gruppo, ACK
negativi, troncati o assenti, revisione cambiata da un altro accesso, effetto visibile o
acustico, persistenza dopo riavvio.


## Prova fisica famiglie mancanti 2026-11-27

Stessa autorizzazione, stesso strumento (`tools/native_physical_check.py`, non modificato) e
stessa procedura della prova del mattino, con la regola aggiuntiva del proprietario: se non
torna neanche il ripristino SDK, fermarsi e non toccare altre camere. Esiti senza valori,
credenziali o indirizzi: `native-physical-check-2026-11-27b.json`.

La campagna si e' **fermata alla terza prova**. Le prime due (image su H8c e su C90 obiettivo 1)
sono passate come stamattina. La terza, osd (giorno della settimana) sulla C6N `ezviz-…-120`
(CS-C6N-R200-1Q5WFL, firmware 5.3.9), ha scritto e verificato il campo e il ripristino nativo
lo ha riportato, ma la SET1003 ha spento anche un byte fuori dal campo: il flag "registrazione
collegata" del rilevamento movimento sul canale 1 (vista SDK `byRelRecordChan[0]`, filo GET1002
bit 0 del byte 1624). Il ripristino SDK con il blob originale e' stato accettato ma il flag e'
rimasto spento; tre minuti dopo era ancora spento.

Misura senza scrivere (relè `sdk-capture`, SET trattenuta, zero scritture inoltrate): l'SDK
serializza il blob originale con il flag attivo e la coda e' identica alla SET nativa (2004
byte). Quindi **non e' un difetto del nativo**: la C6N 1Q5 spegne quel collegamento a ogni
SET1003, qualunque sia il valore inviato, e lo fa anche col percorso SDK di produzione. Sulla
H8c e sulla C90 lo stesso flag attivo e' stato conservato stamattina. Nessuna correzione al
codice e nessuna prova ripetuta. La apply nativa se n'era accorta (`other_ABI_bytes_differing`
= 1) ma ha comunque risposto "salvate e verificate", come fa il percorso SDK, che non controlla
i byte fuori dai campi modificati.

Stato finale: H8c `plate-b` e C90 `site-cam-4` identiche all'inizio (byte SDK, filo e
lettura completa). C6N `ezviz-…-120` diversa in quel solo flag: i campi pubblici di osd e motion
coincidono, cambia la revisione. Il collegamento movimento → registrazione va ripristinato dal
proprietario per un'altra via (per esempio l'app EZVIZ): con la SET1003 non torna.

Tabella gruppo × famiglia (mattino + pomeriggio; "—" = non eseguita per la fermata):

| Gruppo | C6N | H8c | C90 | Nativo predefinito? |
| --- | --- | --- | --- | --- |
| image (luminosita') | si' (`ezviz-…-120`, mattino) | si' (`plate-b`) | si', obiettivo 1 (`site-cam-4`) | **si'**, solo obiettivo 1 |
| osd | **fermata**: flag registrazione movimento spento dalla camera, anche con l'SDK | — | si' (`site-cam-3`, mattino) | no |
| motion | — (stessa SET1003 della osd) | si' (`plate-b`, mattino) | — (obiettivi 1 e 2) | no |
| encoding (bitrate secondario) | — | — | si', obiettivo 1 (`site-cam-5`, mattino, dopo la correzione `STREAM_MAPS`) | no |
| speaker (volume) | si' (`ezviz-…-203`, mattino, forma nuova) | ottobre, forma vecchia; — forma nuova | ottobre, forma vecchia; — forma nuova | probabile, dopo H8c e C90 con la forma nuova |
| recording (pre/post) | si' (`site-cam-6`, mattino) | — | non applicabile (GET1004 non risponde) | no |

In tutte le prove passate: ACK reale `(16, 1, 1, 0)` senza dati, lettura nativa uguale all'SDK,
SET dell'SDK uguale alla nativa sul relè, ripristino nativo esatto, ripristino SDK mai usato.

Raccomandazione per gruppo:

- **image**: puo' diventare predefinito sulle tre famiglie, limitato al primo obiettivo (il
  secondo e' rifiutato localmente perche' GET1067 non ha selettore di canale).
- **osd** e **motion**: no. Prima serve una protezione per la C6N 1Q5: la SET1003 spegne il
  collegamento movimento → registrazione, con l'SDK come col nativo. Proposta (non fatta qui):
  quando la rilettura mostra byte cambiati fuori dai campi del pannello, non dire "verificate"
  ma avvisare; valutare se rifiutare osd/motion su quel modello finche' non si trova una via di
  ripristino. Restano da provare osd su H8c, motion su C6N e C90 (obiettivi 1 e 2). Il problema
  riguarda gia' oggi il percorso SDK di produzione.
- **encoding**: no; provato solo sulla C90 obiettivo 1. Mancano C6N, H8c e il secondo obiettivo.
- **speaker**: probabile; manca la forma nuova della richiesta su H8c e C90.
- **recording**: no; provato solo su una C6N, manca la H8c; la C90 non e' applicabile.


### Ripresa delle prove (2026-11-27, pomeriggio)

Dopo la fermata il proprietario ha chiesto di riprendere escludendo osd e motion sulle C6N, con
una regola in piu': la prova e' fallita se dopo la SET cambia anche un solo byte fuori dal campo,
e ci si ferma del tutto se dopo il ripristino resta un byte diverso dal backup. Stesso strumento,
una camera alla volta. Esito: **7 prove superate, 2 non applicabili**; in nessuna sono cambiati
byte fuori dal campo, il ripristino nativo e' stato sempre esatto e quello SDK non e' mai servito;
la SET dell'SDK, misurata sul rele', coincide con la nativa in tutti i casi. Il motion della C90
(obiettivi 1 e 2) non e' disponibile ne' sul nativo ne' sull'SDK: nessuna scrittura.

| Gruppo | C6N | H8c | C90 | Nativo predefinito? |
| --- | --- | --- | --- | --- |
| image | si' | si' | si', obiettivo 1 | **si'**, solo obiettivo 1 |
| osd | esclusa: la C6N 1Q5 spegne il collegamento movimento -> registrazione (anche con l'SDK) | si' | si' | **si' su H8c e C90**; sulle C6N solo con la protezione sui byte fuori campo |
| motion | esclusa (stessa SET1003) | si' | non disponibile | **si' su H8c**; C6N come osd |
| encoding (bitrate secondario) | si' (`site-cam-6`, 8H8WFL) | si' | si', obiettivi 1 e 2 | **si'** |
| speaker (volume) | si' | si' (forma nuova) | si' (forma nuova) | **si'** |
| recording (pre/post) | si' | si' | non applicabile | **si'** su C6N e H8c |

Resta aperto: la protezione che trasforma in avviso (invece di "salvate e verificate") una
rilettura con byte cambiati fuori dai campi del pannello, da applicare prima di rendere osd e
motion predefiniti sulle C6N; il flag della C6N `ezviz-…-120` va ripristinato dal proprietario.

## Nativo predefinito — 2026-11-27

Decisione del proprietario in chat, il 2026-11-27, sulla base delle tre prove fisiche dello stesso
giorno ("Prova fisica 2026-11-27", "Prova fisica famiglie mancanti 2026-11-27", "Ripresa delle
prove"; esiti in `native-physical-check-2026-11-27*.json`): le impostazioni di **image, encoding,
speaker e recording** usano per default la libreria nativa; **osd e motion restano sull'SDK**.

| Gruppo | Via predefinita | Perche' |
| --- | --- | --- |
| image | nativa sull'obiettivo 1; SDK dagli obiettivi successivi | scrittura nativa verificata su C6N, H8c e C90 (obiettivo 1); GET1067 non ha selettore di canale e la apply rifiuta gli altri obiettivi |
| encoding | nativa | verificata su C6N, H8c e C90 (obiettivi 1 e 2), dopo la correzione `STREAM_MAPS` |
| speaker (volume) | nativa | verificata su C6N, H8c e C90 con la forma attuale della richiesta; l'ingresso audio resta non esposto |
| recording | nativa | verificata su C6N e H8c; sulla C90 la GET1004 non risponde: la lettura nativa da' "non disponibile", come l'SDK |
| osd, motion | SDK | la SET1003 della C6N 1Q5 spegne il collegamento movimento -> registrazione (anche con l'SDK); prima serve la protezione sui byte cambiati fuori dai campi del pannello |

Come funziona (`camera_control`):

- `NATIVE_DEFAULT_GROUPS = frozenset({'image','encoding','speaker','recording'})` e' una costante
  di codice. `settings_path(key, lens, native_settings)` decide la via prima di aprire qualsiasi
  sessione, solo da gruppo, obiettivo e argomento Python privato; nessun campo della richiesta
  HTTP o del worker vi arriva (`test_native_write_gate.py`, statico e dinamico).
- **Lettura** (`action: read`, tutti i gruppi): si apre la sessione nativa solo se almeno un
  gruppo e' nativo e quella SDK solo se almeno uno e' SDK, una dopo l'altra (prima la nativa),
  ciascuna con il proprio login e logout. Il risultato unito ha lo stesso formato di prima:
  gruppi, `unavailable` ed `errors` nell'ordine di `GROUPS`.
- **Salvataggio** (`action: save`, un gruppo): una sola sessione, quella della via del gruppo.
  La revisione mostrata in lettura (sha256 del filo sul nativo, dell'ABI sull'SDK) e' quindi
  quella che il salvataggio verifica; una revisione presa dall'altra via e' rifiutata come
  "cambiate da un altro accesso", senza scrivere.
- **Nessun ripiego silenzioso:** se la sessione nativa fallisce l'errore arriva all'interfaccia
  e l'SDK non viene aperto (e viceversa). Una scrittura incerta non si ripete mai, ne' sulla
  stessa via ne' sull'altra: il salvataggio passa da `sd._worker`, senza nuovi tentativi; solo
  la lettura resta ripetibile con `retry_worker`, sulla stessa via.
- `run(..., _native_settings=True)` forza tutto sul nativo e `_native_settings=False` tutto
  sull'SDK: solo per `tools/native_physical_check.py`, che confronta le due vie. Il default
  (`None`) applica la tabella qui sopra.

Test (telecamera finta in loopback, SDK finto, nessuna DLL): `test_camera_control.NativeDefault`
(vie per gruppo e obiettivo su C6N, H8c, C90 obiettivi 1 e 2; revisioni coerenti; image
sull'obiettivo 2 via SDK; recording C90 non disponibile senza SDK; nessun ripiego) e
`test_native_write_gate` (costante di codice, apply nativa raggiunta dal default solo per i
quattro gruppi anche con campi di richiesta ostili, image sull'obiettivo 2 mai nativa).

Resta da fare prima di spostare osd e motion: la protezione che trasforma in avviso una rilettura
con byte cambiati fuori dai campi del pannello, e il ripristino del flag sulla C6N `ezviz-…-120`.
Il server di produzione non ha ancora ricevuto questa build.

### Passaggio in produzione 2026-11-30

Il 2026-11-30 il proprietario ha deciso: "quando finiscono le prove sulle H8c passa tutto in
produzione". Il commit di passaggio:
- mette `NATIVE_DEFAULT_GROUPS = frozenset(GROUPS)`, cioè anche osd e motion, con la
  protezione `RELREC_CLEARED_BY_SET1003` e il controllo dei byte dopo il SET invariati;
- fa passare image sugli obiettivi ≥2 dal nativo, con il canale nella testata come l'SDK.
  Lettura fisica sulla C90, obiettivo 2: vista uguale all'SDK;
- mette `sd_recordings.WORKER_DOWNLOAD_SDK = False`: download nativo con la seconda testata
  scritta come l'SDK, file identici all'SDK su C6N e C90.

Dopo il passaggio nessuna via predefinita del server carica la DLL. Restano due vie di
ritorno: `_native_settings=False`, solo dagli strumenti, e `WORKER_DOWNLOAD_SDK = True`. Il
dettaglio è in `docs/SERVER_SDK_SURFACE.md`.

### Prove H8c del passaggio, 2026-11-30

Prove in sola lettura della sessione principale, con il codice di 1cda6ce/d9d328a; esiti fuori
dal repository.
- **Ricerca microSD:** `FindFile_V30` e `_V40` uguali all'SDK su una H8c, 9 voci native e 9 SDK
  uguali campo per campo. Quindi anche `FindNextFile_V30` e `FindClose_V30` sono verificate sulla
  H8c.
- **Download nativo contro SDK** sulle 4 clip che restavano incomplete:
  - 3 clip sono identiche byte per byte;
  - la quarta, da 3 s, è più lunga col nativo: 3.959.000 B contro 1.124.712 B dell'SDK, con i
    primi 1.124.712 B identici. Causa: il nativo chiedeva alla camera fino a 5 s oltre la fine
    dell'evento (margine del 24/10), l'SDK l'ora esatta. Correzione, decisa dal proprietario il
    2026-11-30 ("Toglilo come l'SDK"): `native_recordings.REQUEST_END_AS_SDK = True`.
  - Senza margine, con l'SDK in produzione, 10 download H8c su 236 sono stati rifiutati come
    `duration_short` (2-3 s in meno). Il proprietario ha rilassato il controllo:
    `sd_recordings.DURATION_TOLERANCE_S = 4` (main 3ada79e).
- **Scritture:** quella di image sulla C90, obiettivo 2, è verificata
  (`native-physical-check-2026-11-30-image-lens2.json`).

## Protezione osd/motion 2026-11-27

Risposta al difetto della C6N CS-C6N-R200-1Q5WFL (firmware 5.3.9, "Prova fisica famiglie
mancanti"): ogni SET1003 spegne la "registrazione collegata" del movimento sul canale 1, anche con
l'SDK. In `camera_control.save_group`, per osd e motion e su **entrambe le vie** (SDK predefinito
e nativo forzato); nessun nuovo SET, nessun ripristino automatico, via e permessi invariati.

- **Dopo il salvataggio, per tutti i modelli.** Il blob riletto si confronta byte per byte con
  quello letto subito prima del SET, escludendo solo i byte dei campi modificati: vista ABI 7752
  sull'SDK, filo GET1002 di 1968 byte sul nativo (la vista nativa del pannello non contiene i byte
  fuori dai campi; il filo prima e dopo viene da `Settings.checked_original`). Se cambia anche un
  solo byte: `verified=false`, messaggio "Valori salvati, ma la telecamera ha cambiato anche
  impostazioni non toccate dal pannello: salvataggio non verificato." piu' un avviso per byte,
  e `changed_outside` con vista, offset e nome. Offset noti (`KNOWN_OUTSIDE`): `byRelRecordChan[0]`
  (ABI 7240, filo byte 1624 bit 0) da acceso a spento → "La camera ha disattivato la registrazione
  su movimento: riattivala dall'app EZVIZ (byRelRecordChan[0])."; altrimenti avviso generico con
  "vista SDK, offset …" o "filo GET1002, byte …".
- **Prima del salvataggio, sui modelli con il difetto noto.** `RELREC_CLEARED_BY_SET1003 =
  {'CS-C6N-R200-1Q5WFL'}`, confrontato esattamente (maiuscole e spazi a parte) con `row['model']`
  di `ip_cameras`: e' il modello completo che l'aggiunta guidata legge dalla camera
  (`Diagnostics.device_info`), ed e' l'unica fonte disponibile in `camera_control.run` senza
  altre richieste (il login SDK e quello nativo danno solo primo canale e numero di obiettivi).
  "C6N" da solo non basta: la C6N 8H8WFL non ha mostrato il difetto. Se il modello e' in tabella,
  c'e' qualcosa da inviare e il flag letto ora e' acceso (ABI 7240 sull'SDK, bit 0 del byte 1624
  del filo sul nativo), la risposta e' `confirmation_required: true`, `code:
  'relrec_loss_confirmation_required'`, `saved: false`, senza alcun SET. Il pannello mostra la
  spiegazione e "Salva comunque", che rimanda la stessa richiesta con `confirm_relrec_loss: true`;
  poi vale il controllo dopo il salvataggio. La conferma vale solo per quella richiesta; con il
  flag gia' spento non viene chiesta.
- **Permessi.** La rotta accetta `confirm_relrec_loss` solo booleano e solo con `action: save`
  (altrimenti 400), dopo gli stessi controlli di Origin e permesso `configure`/amministratore; in
  `camera_control` arriva solo a `save_group` come `request.get(...) is True` e non entra in
  `settings_path` (`test_native_write_gate`).

Test (telecamera finta in loopback e SDK finto, nessuna DLL): `test_picture_protection.py`
(flag spento dal SET su SDK e nativo → avviso; modello in tabella con flag acceso → conferma e zero
SET; con conferma → un SET e avviso; flag gia' spento → niente conferma; modello non in tabella →
niente conferma ma controllo attivo; offset sconosciuto → avviso generico), `test_native_write_gate`
(il campo non cambia via ne' apply), `test_camera_control.Routes` (validazione del campo) e
`test_settings_confirm.js` (dialogo "Salva comunque"). Il passaggio di osd e motion al nativo
predefinito resta una decisione separata del proprietario.


### Prova fisica motion 2026-11-30 (C6N 8H8WFL)

Autorizzata dal proprietario ed eseguita dalla sessione principale con
`tools/native_physical_check.py check`:
- camera: C6N CS-C6N-R200-8H8WFL, firmware 5.3.8 (2026-04-29), diversa dall'altra C6N;
- gruppo motion, campo sensitivity +1, poi ripristino.

Esiti:
- **Prova a vuoto:** lettura uguale sulle due vie, ripristino esatto; 5 byte di differenza nota
  fra la vista nativa e quella ABI.
- **Scrittura nativa** (`camera_native_piccfg_set`): verificata da rilettura nativa e SDK.
  Nessun byte cambiato fuori dal campo; byte SDK uguali agli attesi.
- **Ripristino nativo:** filo e byte SDK uguali al backup, SDK non usato per il ripristino; la
  lettura finale è uguale a quella iniziale.
- **Registrazione su movimento:** `byRelRecordChan[0]` = 1 e `byEnableHandleMotion` = 1 prima e
  dopo, e l'sha256 di GET1002 è uguale prima e dopo. Sulla 8H8WFL il SET1003 non spegne la
  registrazione su movimento: il difetto resta solo della 1Q5WFL, quindi
  `RELREC_CLEARED_BY_SET1003` resta com'è.

Scritture native di motion verificate: C6N 8H8WFL e H8c; sulla C90 il gruppo non è disponibile
su entrambe le vie. Esito completo e backup sono fuori dal repository.
`docs/native-physical-check-2026-11-30-motion.json` ne conserva la sintesi anonima. Il
passaggio di osd e motion al nativo predefinito resta una decisione del proprietario.

## Coverage per family — 2026-11-27

Status: **the DLL cannot be removed yet.** This section supersedes the per-area
summary at the top for the counts; the dated sections above keep their evidence.
Source of truth: `docs/sdk-api-inventory.json`, where every exported function and
GET/SET identifier now carries a `family`, a `coverage` class and its evidence;
`tools/sdk_families.py table` prints the table below and
`tools/sdk_inventory_merge.py` rebuilds the inventory from `docs/coverage/*.json`.

### How the evidence was obtained

- **Original-SDK bench.** `tools/sdk_oracle.py` serves a fake device on
  127.0.0.1 and logs the original HCNetSDK V6.1.9.4 in with a fully synthetic
  login. The reply shape was measured on 2026-11-27 from one read-only C90 login
  through a login-only relay (raw bytes outside the repository): first reply third
  header word 0x01000063, second reply 252 body bytes with a fourth header word
  whose high byte is 5 (values in the bench are invented). Per family,
  `tools/<family>_sdk_capture.py` records what the SDK sends and accepts on
  synthetic inputs; `test_*_sdk_*fixtures.json` hold the results and the tests
  compare the native serializers without loading the DLL.
- **Not compared on the bench:** the auth word and header bytes 24:30. With its
  `...0101` login the SDK sends the client MAC there and an auth word that does not
  follow `camera_native_auth.auth_word`; the native `...0001` login and auth word
  are the ones the real cameras accept.
- **Physical read-only check** (owner go-ahead, `tools/physical_read_check.py`, one
  camera at a time: one C6N, one H8c and one C90 with both lenses). The native read
  equals the SDK read for 37 inventory names, 33 of them on all three models; 70
  names are refused by all three models with the same SDK error on both paths (the
  camera answers status 13: SDK error 23); GET_CMS_CFG is answered by none of them
  (connection closed, SDK error 9 on both paths); no open difference remains. Every
  inventory entry checked carries a per-model `camera_support` field. Fixes made
  after the first runs and re-checked on the cameras: Login_V30/V40 bytes 57-58,
  GetPTZProtocol built-in table on status 13, GetDVRWorkState_V30 error 43 on the
  eight-slot reply, GET 5053 BE16 size word, SDK error codes on refusals (23, 6, 1000,
  9, 10), checker buffer of 256 KB (GET_PICCFG_V40 is a 77,140-byte structure). See
  `docs/native-physical-read-audit-2026-11-27.json`.
- **Physical read-only check, 2026-11-28 extension** (same tool, one C6N and one C90 with
  both lenses; the only H8c cameras are the plate cameras and were not used). 189 more
  priority-1 reads compared with the SDK on the bench were added (bulk GetDVRConfig,
  GetDeviceConfig and GetSTDConfig-XML GETs, audio/alarm/PTZ/fn_getset/playback GETs,
  GetDVRWorkState, GetUpnpNatState, GetRtspConfig, GetDeviceStatus, GetVideoEffect,
  GetAlarmOut/_V30, GetSTDConfig, GetSTDAbility, FindDVRLog/_V30/_V50, Logout_V30); reads
  whose payload is a secret, long-connection lists and searches without an SDK-structure
  view were left out. 58 inventory names are now equal to the SDK on a real camera;
  most of the new GETs are refused by both models with SDK error 23 on both paths. Open
  differences, both models: GET_SECURITYMODE and GET_ALARMSOUNDMODE (24-byte camera reply
  accepted by the SDK, refused by the native shape check), GET_DEVICECFG_V50 (same wire
  reply, structure view differs at offsets 138-139, 165, 169, 236). Not compared: the SDK
  sends GET_SNMPCFG_V30 as 0x1110d7 and GET_GBT28181_SERVICE_CFG with a non-GET tunnel
  request (held by the relay), refuses GET_FTPCFG_V40 locally (error 17); the native log
  searches timed out after the ACK in the full runs. See
  `docs/native-physical-read-audit-2026-11-28.json`.
- **Session lifetime** (`tools/session_lifetime_check.py`, C6N and C90): native `...0001`
  sessions are refused with status 151 already 10 s after login; `SessionV2` (`...0101`
  login, auth word growing one per second) answers at 10/30/60/300 s with no re-login
  and no keepalive. See `docs/native-session-lifetime-audit-2026-11-27.json`.
- **Talk codec**: all 15 answered channels of 10 owner cameras use AAC 16 kHz; none
  selects codec 0 (the SDK "G722", Siren 7). See `docs/native-talk-codec-audit-2026-11-27.json`.
- **EZVIZ alternatives** (`tools/ezviz_alternatives_check.py`, C6N, H8c, C90): only the
  EZVIZ `servicesSwitch` endpoint answers; the other ISAPI endpoints are refused or not
  recognised and the alternative configuration GETs answer status 13. See
  `docs/ezviz-alternatives-audit-2026-11-27.json`.
- **pyEzvizApi on the cameras** (read-only run by the coordinating session, not the native
  code): port 8443 accepts TLS 1.2 and the V40 login on C6N and C90 (H8c resets the
  handshake). Native `SessionTls` (timed word, certificate pinned per camera by owner
  decision, reset close like the SDK) is physically verified for reads on one C6N (time
  GET status 1 at 10/60/300 s, no relogin) and one C90 (status 1 at 10/60 s with the reset
  close; the evening's `--close fin` run closed only the probe with FIN, the session
  connections still with a reset, so a FIN close of the session is untested); a run on another C90 with live views open was inconclusive; ability types 17 and 5 answer on all three models
  (C90 PTZAbility status 1000 on the fixed lens); GET3398 EZVIZ_ACCESS_CFG answers
  516 bytes on C6N and C90, the size of our layout; the H8c login serial has 42
  characters and passes the R11 suffix check. See
  `docs/pyezvizapi-physical-audit-2026-11-27.json`.
- No physical write was made by this work. Writes, control, motion, audio
  output, arming and destructive operations have serializers compared with the
  SDK where stated, behind explicit private arguments, exercised only on loopback.

### Totals

| | Functions (815) | GET/SET identifiers (1,999) |
| --- | ---: | ---: |
| Physically verified (reads) | 22 | 37 |
| Compared with the SDK (not physical) | 338 | 937 |
| Implemented, loopback only | 110 | 2 |
| Not applicable to the available devices | 329 | 985 |
| Not done | 16 | 38 |

Bench techniques used since the first table (all black-box, loopback, synthetic data):
size scans until the SDK stops answering error 17, one-byte perturbation of inputs and
replies, generated layouts (`tools/bulk_config_capture.py`, `tools/*_sdk_capture.py`),
GetDeviceConfig/STD call-shape discovery, preview and device-initiated sessions on the
fake device. Families of devices the owner does not have may now be `compared_sdk`:
their serializers match the SDK on the bench, but no such device exists to verify them.

### Per family

Columns are cumulative: "Implementate" includes the compared and verified ones,
"Confrontate con SDK" includes the verified ones. Priority 1 = declared by the
owner's cameras; 2 = machinery they need; 3 = other device families.
"Not applicable" means the owner has no device of that family (NVR/DVR,
decoders/video walls, access control, thermal, ITS, alarm panels, court
recorders, capture cards); it is not a claim that the API is replaced.

| Famiglia | Priorita | Tipo | Totale | Implementate | Confrontate con SDK | Verificate fisicamente | Non applicabili | Da fare |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Capability / ability (`ability`) | 1 | funzioni | 2 | 2 | 2 | 1 | 0 | 0 |
| Allarmi, eventi, ascolto, callback messaggi (`alarm`) | 1 | funzioni | 24 | 24 | 20 | 0 | 0 | 0 |
| Allarmi, eventi, ascolto, callback messaggi (`alarm`) | 1 | comandi GET/SET | 99 | 67 | 67 | 2 | 29 | 3 |
| Audio, voce, talk, codec G.711/G.722/G.726 (`audio`) | 1 | funzioni | 35 | 35 | 15 | 2 | 0 | 0 |
| Audio, voce, talk, codec G.711/G.722/G.726 (`audio`) | 1 | comandi GET/SET | 34 | 30 | 30 | 2 | 4 | 0 |
| Configurazione generica GET/SET e connessioni lunghe (`config`) | 1 | funzioni | 26 | 24 | 13 | 4 | 0 | 2 |
| Configurazione generica GET/SET e connessioni lunghe (`config`) | 1 | comandi GET/SET | 225 | 166 | 165 | 10 | 51 | 8 |
| Manutenzione: ora, rete, utenti, log, disco, upgrade, reboot, file (`maintenance`) | 1 | funzioni | 73 | 64 | 53 | 1 | 7 | 2 |
| Manutenzione: ora, rete, utenti, log, disco, upgrade, reboot, file (`maintenance`) | 1 | comandi GET/SET | 186 | 166 | 165 | 17 | 14 | 6 |
| Ricerca file, playback, download, lock (`playback`) | 1 | funzioni | 77 | 77 | 70 | 5 | 0 | 0 |
| Ricerca file, playback, download, lock (`playback`) | 1 | comandi GET/SET | 57 | 38 | 38 | 3 | 16 | 3 |
| Anteprima / stream, callback dati, snapshot (`preview`) | 1 | funzioni | 33 | 29 | 19 | 1 | 4 | 0 |
| Anteprima / stream, callback dati, snapshot (`preview`) | 1 | comandi GET/SET | 50 | 38 | 38 | 2 | 8 | 4 |
| PTZ, preset, cruise, track (`ptz`) | 1 | funzioni | 29 | 29 | 29 | 1 | 0 | 0 |
| PTZ, preset, cruise, track (`ptz`) | 1 | comandi GET/SET | 55 | 46 | 46 | 1 | 9 | 0 |
| Sessione, login, logout, keepalive (`session`) | 1 | funzioni | 7 | 7 | 7 | 6 | 0 | 0 |
| Tunnel STDXML / ISAPI (`stdxml`) | 1 | funzioni | 3 | 3 | 3 | 1 | 0 | 0 |
| Rendering e decodifica lato client (PlayCtrl, DirectDraw, suono) (`client_render`) | 2 | funzioni | 35 | 31 | 4 | 0 | 4 | 0 |
| Runtime locale SDK (init, timeout, log, errori, versione) (`runtime`) | 2 | funzioni | 39 | 36 | 18 | 0 | 0 | 3 |
| Seriale trasparente RS-232/485 (`serial`) | 2 | funzioni | 9 | 9 | 8 | 0 | 0 | 0 |
| Seriale trasparente RS-232/485 (`serial`) | 2 | comandi GET/SET | 16 | 7 | 7 | 0 | 8 | 1 |
| Controllo accessi, citofoni, campanelli (`access_intercom`) | 3 | funzioni | 1 | 0 | 0 | 0 | 1 | 0 |
| Controllo accessi, citofoni, campanelli (`access_intercom`) | 3 | comandi GET/SET | 177 | 0 | 0 | 0 | 177 | 0 |
| Centrali d'allarme (`alarm_host`) | 3 | funzioni | 28 | 0 | 0 | 0 | 28 | 0 |
| Centrali d'allarme (`alarm_host`) | 3 | comandi GET/SET | 102 | 0 | 0 | 0 | 102 | 0 |
| Schede di cattura (_Card) e DirectDraw (`card_ddraw`) | 3 | funzioni | 25 | 0 | 0 | 0 | 25 | 0 |
| Banche dati volti / snapshot / liste (`face_db`) | 3 | funzioni | 40 | 40 | 40 | 0 | 0 | 0 |
| Banche dati volti / snapshot / liste (`face_db`) | 3 | comandi GET/SET | 48 | 47 | 47 | 0 | 0 | 1 |
| Registrazione interrogatori / tribunale (`inquest_court`) | 3 | funzioni | 36 | 0 | 0 | 0 | 36 | 0 |
| Registrazione interrogatori / tribunale (`inquest_court`) | 3 | comandi GET/SET | 11 | 0 | 0 | 0 | 11 | 0 |
| ITS, traffico, veicoli, parcheggi (`its_traffic`) | 3 | funzioni | 18 | 0 | 0 | 0 | 18 | 0 |
| ITS, traffico, veicoli, parcheggi (`its_traffic`) | 3 | comandi GET/SET | 100 | 0 | 0 | 0 | 100 | 0 |
| Matrici, decoder, videowall, schermi (`matrix_decoder`) | 3 | funzioni | 166 | 3 | 2 | 0 | 163 | 0 |
| Matrici, decoder, videowall, schermi (`matrix_decoder`) | 3 | comandi GET/SET | 250 | 0 | 0 | 0 | 250 | 0 |
| NVR/DVR: RAID, array, dischi IP-SAN, canali IP (`nvr_storage`) | 3 | funzioni | 38 | 0 | 0 | 0 | 38 | 0 |
| NVR/DVR: RAID, array, dischi IP-SAN, canali IP (`nvr_storage`) | 3 | comandi GET/SET | 141 | 0 | 0 | 0 | 141 | 0 |
| Altri dispositivi (LED, GPS, SMS, cloud, misc.) (`other_device`) | 3 | funzioni | 38 | 32 | 32 | 0 | 0 | 6 |
| Altri dispositivi (LED, GPS, SMS, cloud, misc.) (`other_device`) | 3 | comandi GET/SET | 185 | 176 | 176 | 0 | 0 | 9 |
| Termografia e antincendio (`thermal`) | 3 | funzioni | 5 | 0 | 0 | 0 | 5 | 0 |
| Termografia e antincendio (`thermal`) | 3 | comandi GET/SET | 65 | 0 | 0 | 0 | 65 | 0 |
| Analisi video VCA / smart (`vca_analytics`) | 3 | funzioni | 28 | 25 | 25 | 0 | 0 | 3 |
| Analisi video VCA / smart (`vca_analytics`) | 3 | comandi GET/SET | 198 | 195 | 195 | 0 | 0 | 3 |

### What still prevents removing the DLL

**Owner goal changed on 2026-11-30:** the 100% target is now what the server actually uses,
native and physically verified on C6N, H8c and C90; see `docs/SERVER_SDK_SURFACE.md` (kept
in step with the production code by `test_server_sdk_surface.py`). The counts below cover the
whole inventory, which is now optional beyond that surface.

Missing to 100%: **54 entries** still "not done" (16 functions, 38 GET/SET identifiers).

1. **Owner decision (2026-11-27):** in production only the image, encoding, speaker and
   recording groups are native. OSD/motion on native, any other family wired to the
   server, and the removal of the HCNetSDK DLL happen ONLY at 100% coverage, i.e. with
   no "not done" entry left in the inventory. None of the modules of this work is used
   by a route or worker.
2. **Physical verification covers reads only:** 58 names of
   `docs/coverage/physical_reads.json` verified on one camera per model (C6N, H8c, C90;
   the 2026-11-28 extension ran on C6N and C90 only); no physical write, control,
   stream, talk or alarm session of any new module.
3. **Native session lifetime:** confirmed physically (C6N, C90): the `...0001` session
   with a frozen auth word gets 151 after ~5-10 s even with the login connection kept
   open; with the timed word (R1, `native-timed`) and with `SessionV2` it lasts 300 s.
   Owner decision: the microSD path moves to `SessionV2` (the only production change of
   this work); its keepalives carry the timed word and a 10 s and a 2 s tail clip
   completed on an H8c.
4. **Generic configuration:** 38 identifiers still not done. By measured cause (the
   bulk work's own count, `docs/coverage/bulk_config.json`, fourth pass): long-connection
   StartRemoteConfig/GetDeviceStatus identifiers whose elements the SDK never delivers on
   the bench, every Get/Set*Config shape refused, SDK crashes or timeouts on synthetic
   input, learned serializer or reply shape not matching the SDK, degenerate replies,
   STD structure mode (`byDataType` 0) not reproduced, list replies. The long-connection
   protocol itself is measured (ACK, status blocks 1000/1001/1002; for the "silent"
   identifiers the SDK ignores the callback and hands the elements only to
   NET_DVR_GetNextRemoteConfig, after checking their first bytes, e.g. a size field) and
   17 of its GETs are compared (IPV6_LIST, HISTORY_VALUE, FC, ALL_REMOTECONTROLLER_LIST,
   SCHEDULE_INFO, RECORD_SEGMENT_CFG and WIFI_CLIENT_LIST_INFO added in round 7). Channel
   bitmaps that the SDK turns into channel-number lists are now modelled
   (GET_EXCEPTIONCFG_V40 compared); STD SETs answered with status 2 or 13 and an empty
   body return the SDK's error 2 / 23 (`status2_error`, 117 rows) instead of an
   uncertain outcome. Maintenance family (round 7, `docs/coverage/fn_maintenance_getset.json`):
   12 more compared (USERCFG_V30 GET, DEVICECFG_V50, CERT, STREAM_DST_COMPRESSIONINFO,
   CLOUD_URL in XML mode, DEV_LOGIN_RET_INFO answered locally from the login; SET USERCFG,
   USERCFG_EX, PRIVILEGE_PASSWORD, USER_RIGHT_CFG, OPERATION_TIME_CFG, EZVIZ_ACCESS_CFG);
   user names and passwords travel XORed with the fixed key 73 8B 55 44. Round 8
   (priority 1 only): GET_ALARMINCFG_V40 (bitmap lists and byte-flag pairs) and
   GET_ALARMIN_PARAM_LIST/_V50 (zone id = '%04u' of the condition DWORDs; above 9999 the
   SDK overflows the field, the native code refuses) compared; 55 of the 61 priority-1
   identifiers that were implemented but not compared now match the SDK (47 binary, 8 PTZ
   GETs in XML); SET_PICCFG, _EX, _V40, REMOTECONTROLLER_PERMISION_CFG, SOCKS_CFG and
   CONNECT_POS_CFG stay implemented: the generic serializer does not match the SDK on them
   (not the path used by the hooked settings writes). Per-name blockers in the inventory
   now come from the family work, not from the generic family text. See
   `docs/integration/bulk-config.md`.
5. **Functions still open (16):**
   - maintenance (3): CloseUploadHandle closes only PicUpload handles (FALSE 12 on every
     file-transfer handle); GetDownloadStateInfo never returns TRUE; StopUpgrade never
     returns TRUE (ACK -> 12, body -> 43);
   - config (3): CommandDevice sends no request; Get/SetAlarmSubscribe (error 23 = login
     capability byte 102 bit 0x10; with it the SDK sends an ISAPI subscribeEvent on the
     armed alarm channel, reply block type 166 whose success form is not found);
   - runtime (3): GetOverlayFontPath/SetOverlayFontPath crash the SDK; IsSupport describes
     the vendor renderer of this PC, which native code does not have;
   - preview (2): RealPlaySpecial (RTSP data plane: the SDK completes
     DESCRIBE/SETUP/PLAY but no offered RTP framing reached a callback), SetESCallBack
     (never called, also with IMKH headers and real PS from the fixtures);
   - other device families (34): EZVIZ users (tunnelled login, reply format not found),
     GetAddrInfoByServer, listeners (StartServer resets the connection;
     StartRecvNakedDataListen listens on the LAN address even when given 127.0.0.1, so the
     probe stopped), picture-returning functions (GetFaceMatchPic and GetBlockListPicture
     leave the output unchanged for every body and buffer tried), input shapes not found,
 VerifyCalibration (the changing tail
     is the caller's input pointer; an 8-byte reply makes the SDK write to an arbitrary
     address), AlgoDebug (ACK -> 41, body -> 43), GetBMPByTime (error 23 whatever the login
     reply).

   Closed since the previous list: Get/SetPositionRule and _V41 (coordinates x 1000 with the
   SDK's own rounding rule, grid 160 -> 20 bytes), DetectImage/_V50 (image length at 160,
   pointer at 184; reply of 30 records of 36 bytes plus images), FindNextSmartPicture,
   FindNextSnapPic, GetFileByName_V50 (char* device name at 0, local file
   at 8, same OPEN as GetFileByName), InsertRecordLabel (the SDK returns TRUE whatever
   the reply; native behind the write gate), StartDownloadFile/StartUploadFile and their progress,
   state and stop functions (8; layout found through an ISAPI-mode bench login that turned
   error 17 into 35: 416-byte structure, then re-measured on the private login; transfers
   behind the destructive gate), GetPicture (picture written to the caller's file, 20
   scenarios compared file by file), GetLinkAddr (local address of the preview/playback
   link), GetPictureModel, the four face/snapshot DB progress functions and StopSearchDB,
   VcalibUpgrade (behind the destructive gate); the nine client-rendering functions (the SDK's
   windowless answers; the hidden-window PlayCtrl path is not reproduced), secret keys,
   NPQ, standard data callbacks, SetTransparentDataCallBack, resolve server, T1 test (4),
   picture upload (3), UploadFile,
   StartUpgrade, UploadSend, GetUploadResult, SetDevXmlLen, SetSDKSecretKey. Per-name
   blockers are in the inventory.
6. **SDK "G722" codec (Siren 7, 16 kbit/s):** not implementable cleanly (the ITU text
   defers tables and fixed-point arithmetic to the reference C code and has no 16 kbit/s
   mode). The owner cameras never select it (all talk channels AAC 16 kHz). Owner
   decision: an optional external program behind `camera_native_g7221_external` (pipes
   only, installed by the owner under Polycom's licence); until it exists and passes
   `tools/g7221_external_check.py`, the codec is unavailable.
7. **Beyond the SDK:** the EZVIZ alternative read paths were checked on the cameras:
   only `servicesSwitch` answers; no public alternative gives the C90 recording
   schedule, the lens-2 image parameters, PTZ status or the Wi-Fi BSSID on these models.
   The EZVIZ local framing needs a cloud-issued key and is not used.
8. **Other device families** (NVR, decoders, access control, thermal, ITS, alarm panels,
   court recorders, capture cards) remain not applicable unless their serializers were
   captured; none can be verified without such devices.
9. **SET1005 recording:** by owner decision `apply` keeps the byte-preserving
   serializer; `encode_payload_sdk` is reference evidence only.

## Correzioni da confronto pyEzvizApi 2026-11-27

Confronto indipendente con pyEzvizApi 57be4a4 (sola lettura) e misure dell'SDK V6.1.9.4
sul banco loopback. Dettagli: `docs/integration/session.md` (sezione finale).

| Voce | Correzione | Verifica |
| --- | --- | --- |
| R1 parola del login 0001 | id sessione + secondi tick dal login | banco: parola SDK = nativa a 0/4/12/18 s; finti con tolleranza 5 s |
| R2 keepalive download | firmato con la parola temporizzata; diagnostica numerica (tipo, dimensione, secondi dal login, `end_cause`, `control_status`) | banco: l'SDK manda 0x30109 ogni 5 s in una pausa di 18 s, parola temporizzata (5, 10, 15 s) |
| R5 logout | stato registrato (`logout_status`), inviato anche dopo lo stop | loopback |
| R6 PTZ STOP | parola temporizzata, nuovo login se la sessione ha 60 s o risponde 151; ACK atteso dall'invio; reset se manca l'ACK dello START | loopback |
| R9/R10 risposte | ACK solo da 16 byte (stato 151/30/34 prima della dimensione); lettura con stato diverso da 1 = errore; classificatore unico `camera_native_header_reply` | fixture SDK PTZ/ability/GET e sessione |
| R11 seriale | rifiuto se il seriale del login non è quello registrato | loopback |
| blocco 19 | byte, durata e fotogrammi annunciati; secondo blocco 19 | loopback |
| pin TLS per camera | `tls_sha256` facoltativo in `ip_cameras.ini` (64 esadecimali, anche a coppie con i due punti): `SessionTls` e `tools/session_tls_check.py` lo usano se manca `pin_sha256`/`--pin`; mai restituito dalle API né scritto dal pannello; `SessionTls` resta non collegato a rotte o worker | loopback: impronta della riga accettata, impronta sbagliata rifiutata prima di inviare credenziali |

Prova fisica in sola lettura (sessione di coordinamento, 2026-11-27): `native-timed`
risponde stato 1 a 10/30/60/300 s su C6N e C90, dove `native` riceve 151; sull'H8c i due
`incomplete_transfer` del giorno verificato sono spezzoni in coda al file, una clip da 10 s
e una in coda da 2 s finiscono `complete` con keepalive temporizzati accettati e logout
con stato 1 (nessun `empty_stream`: il diff 3 non serve). Vedi
`docs/native-session-lifetime-audit-2026-11-27.json`. Gli stati dell'inventario non
cambiano: login e logout erano già `physically_verified`, il PTZ resta senza prova fisica
(nessun movimento), e il download SD non è stato confrontato con l'SDK sulle camere.
