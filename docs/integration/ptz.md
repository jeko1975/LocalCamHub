<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Family `ptz`: native PTZ functions and configuration identifiers

State on 2026-11-27: **native serializers compared byte for byte with the original
HCNetSDK V6.1.9.4 on a loopback fake device; transports tested only on a loopback fake
camera.** No real camera was contacted, nothing moved, the DLL is never loaded by the
runtime modules or the unit tests. Production keeps its ONVIF PTZ controls; no HTTP
route, worker field or setting can reach these modules.

Per-name status: `docs/coverage/ptz.json` (29 functions, 55 configuration identifiers):
62 `sdk_compared`, 8 `implemented_loopback`, 9 `not_applicable_available_devices`,
5 `not_done` (before the second capture: 23 / 0 / 9 / 38, plus 14 client-side).

## Modules

| Module | Content |
| --- | --- |
| `camera_native_ptz.py` | existing candidate: movement 0x30200/0x30203, presets, cruise, track, legacy PTZPOS GET/SET, bounded pulses, emergency stop |
| `camera_native_ptz_api.py` | `PtzApi`: one method per SDK function (`FUNCTIONS` maps names), preview handles on a live native preview, new SDK-captured requests |
| `camera_native_ptz_config.py` | the 55 GET/SET identifiers, measured wire `PROFILES`, `REQUEST_ONLY` numbers, `read`/`write` (dispatches to the measured module) |
| `camera_native_ptz_struct.py` | documented structures (ABI little endian, wire big endian), BCD helpers, semantic checks |
| `camera_native_ptz_measured.py` | undocumented structures: SDK views and requests from black-box byte/bit maps, guarded writes |
| `camera_native_ptz_layouts.py` | GENERATED maps (`tools/ptz_sdk_capture_extended.py generate`), verified rows only |
| `camera_native_ptz_std.py` | GetSTDConfig identifiers: the ISAPI request the SDK sends (0x117000), raw XML reply |
| `tools/ptz_sdk_capture.py` | owner-run capture through `tools/sdk_oracle.py` (synthetic login only, no relay option) |
| `tools/ptz_sdk_capture_extended.py` | second capture: live preview handles, call-shape and byte-map learning, STD requests |
| `test_ptz_sdk_fixtures.json` | the first capture (391 cases, synthetic inputs, no camera data) |
| `test_ptz_sdk_extended_fixtures.json` | the second capture (synthetic inputs, loopback only) |

Tests: `test_native_ptz_sdk_contract.py` (fixture vs native), `test_native_ptz_api.py`,
`test_native_ptz_config.py`, `test_native_ptz_struct.py`, `test_native_ptz_measured.py`,
`test_native_ptz_std.py`, existing `test_native_ptz.py`.
Loopback tests use `native_ptz_test_support.PtzCamera` on top of
`native_control_test_support.FakeCamera` (real native login, auth word verified).

## How to call

```python
import camera_native_ptz_api as api
import camera_native_ptz_config as config

facade = api.PtzApi(session)                              # read-only; stop still works
facade.ptz_control_other(1, 23, 1)                        # PAN_LEFT stop (emergency socket)
moving = api.PtzApi(session, _allow_motion=True)          # private, explicit
moving.ptz_control_with_speed_other(1, 23, 0, 3)          # bounded pulse: start, 0.2 s, stop
handle = moving.open_preview_handle(1, 'main')            # RealPlay_V40 analog: a live native preview
moving.ptz_preset(handle, 39, 2)                          # NET_DVR_PTZPreset(lRealHandle, GOTO, 2): new socket
moving.ptz_preset_ex(handle, 39, 2)                       # _EX: same request on the preview socket, no reply read
moving.close_preview_handle(handle)                       # StopRealPlay analog
config.read(session, 'NET_DVR_GET_PTZLOCKCFG', 1)        # undocumented: {'abi': SDK bytes, '_wire', 'revision'}
config.read(session, 'NET_DVR_GET_PTZSCOPE', 1)          # values, ABI bytes, wire, revision
config.write(session, 'NET_DVR_SET_PTZ_PARKACTION_CFG', 1, revision, values,
             _allow_write=True, _allow_motion=True)
```

`session` is an authenticated `camera_native.Session`.

## Wire forms measured from the SDK

Header: 16 bytes BE (size, family, auth, command) + client IPv4 reversed + session id +
8 bytes + tail. The SDK sets family **0x63000002 exactly when it puts the channel BE16
at header bytes 30:32**, otherwise 0x63000000 (every PTZ capture). Not compared: the auth
word and bytes 24:30 (the SDK's login variant and client MAC; the native login is the
one real cameras accept).

| SDK function / identifier | Wire | Tail (after byte 32) | Notes |
| --- | --- | --- | --- |
| PTZControl_Other | 0x30200 | ch, cmd (stop = ~cmd) | 52 commands x start/stop x 2 channels equal |
| PTZControlWithSpeed_Other | 0x30203 | ch, cmd/~cmd, speed | speeds 1..7 equal |
| PTZPreset_Other | 0x30200 | ch, cmd, index | 8/9/39 x 1..300 |
| PTZCruise_Other | 0x30200 | ch, cmd, route B, point B, value H | |
| PTZTrack_Other | 0x30200 | ch, cmd | |
| TransPTZ_Other | 0x30601 | BE32 2, ch, raw code | the constant 2 is undocumented |
| PTZSelZoomIn_EX | 0x30290 | ch, xTop, yTop, xBottom, yBottom, bCounter (BE32) | |
| GetPTZCtrl_Other | 0x30201 | ch | |
| FocusOnePush | 0x113003 | ch | channel at 30:32 |
| ResetLens | 0x113004 | ch | no header channel |
| GetPTZCruise | 0x30210 | ch, route | channel at 30:32; 128-byte reply copied unchanged |
| GetPTZProtocol | 0x111080 | none | reply 4008: BE32 size, 200 x (type, 16 bytes), count |
| GetPTZProtocol_Ex | 0x4055d | ch | reply 4008: BE32 size, count, entries; SDK copies `count` entries |
| GetPtzPosition | 0x100091 | ch, id byte + 3 zero | 84-byte BE `NET_DVR_PTZ_POSITION` |
| SetPtzPosition | 0x100090 | ch, id byte + 3 zero, BE struct | |
| GET/SET_PTZPOS (293/292) | 0x30292 / 0x30291 | ch / none | GET has channel at 30:32, SET is channel-less |
| GET_PTZSCOPE (294) | 0x30293 | ch | plain 12-byte BE reply |
| GET/SET_CRUISE (1020/1021) | 0x1100e0 / 0x1100e1 | none | 196-byte body, BE32 size 196, ABI 148 + 48 zero; lChannel is not transmitted |
| GET/SET_PTZ_PARKACTION_CFG | 0x11330d / 0x11330e | ch (+ body) | BE16 size + 2 zero bytes, 144 bytes |
| SET_PRESET_NAME (3382) | 0x113412 | ch + body | BE16 size form, 104 bytes |

`REQUEST_ONLY` in `camera_native_ptz_config.py` lists the GET requests whose command
word and tail are measured but which have no native codec (zero-channel zoom, wiper,
focusing state: not applicable to the owner's cameras). They are refused before any traffic.

### Preview handles (second capture)

`NET_DVR_RealPlay_V40` on the fake device (OPEN `0x30000` answered with the bare ACK,
synthetic PS bytes streamed), then every handle function, preview channels 1 and 2
(main and sub stream):

* plain variants (`PTZControl`, `PTZControlWithSpeed`, `PTZPreset`, `PTZCruise`,
  `PTZTrack`, `TransPTZ`, `GetPTZCtrl`, `PTZSelZoomIn`): exactly the `_Other` (or
  `PTZSelZoomIn_EX`) request for the preview's channel, on a **new connection**, reply
  read as for `_Other` (status 0 / 2 / close gave errors 9 / 2 / 9);
* `_EX` variants: the same request on the **preview socket**; the SDK returns TRUE at once
  and never reads a reply (no reply, status 0 and a closed stream all gave TRUE; the
  status-0 reply reached the data callback as stream data);
* the stream type does not change any request; after `StopRealPlay` every handle call
  fails with error 12 and sends nothing.

Native: `open_preview_handle(channel, stream, **options)` opens a
`camera_native_preview` preview and returns its lRealHandle (`attach_preview_handle`
registers a caller-owned one); plain variants send the `_Other` request, `_EX` variants
use `RealPlay.send_control` (one send under the preview's send lock, shared with the
heartbeat; reply bytes go to the data callback as in the SDK).

### Undocumented structures (second capture)

For each identifier the capture searched the output/input buffer size the SDK accepts
(error 17 otherwise), the one reply shape it accepts, then learned which reply byte or
bit lands in each structure byte on 40 random bodies and checked the map on fresh random,
all-0xFF and all-zero bodies (SETs: structure -> request tail, bit maps included). The
GENERATED table holds only rows with 0 mismatches. Field names are not public: values
are SDK ABI bytes (`abi`).

| Identifier | Call | Wire GET / SET | ABI | Reply / body | Notes |
| --- | --- | --- | --- | --- | --- |
| DECODERCFG | DVR | 0x20230 / 0x20231 | 400 | dword 64 | preset bitmap expanded to 128 bytes, cruise/track bitmaps copied as raw bytes (SDK quirk) |
| DECODERCFG_V30 | DVR | 0x110070 / 0x110071 | 784 | dword 112 | three 256-bit maps expanded to 0/1 bytes |
| DECODERCFG_V40 | DVR | 0x110070 / 0x110071 | 1040 | dword 112 | only 16 bits of each map expanded; the SDK accepts any output size (writes 1040 bytes); SET has no header channel |
| PTZ_CTRL_INFO | DVR | 0x11152c / 0x11152b | 72 | dword 72 | |
| PRESET_NUM, PTZCRUISE_NUM | DVR | 0x11301d, 0x11301e | 20 | dword 20 | GET only |
| PTZ_POINT | DVR | 0x113031 / 0x113032 | 8 | 4 bytes | two float32 = BE16 / 1000; SET rounds below 6.5536 and truncates above (measured), native refuses values outside 0..65.535 |
| PTZOSDCFG, POWEROFFMEMCFG | DVR | 0x11303e/0x11303f, 0x113049/0x11304a | 132 | dword 132 | the SDK accepts any reply size; native only 132 |
| PTZLOCKCFG | DVR | 0x11305d / 0x11305e | 128 | dword 128 | same |
| AUDIO_LIMIT_ALARM_CFG | DVR | 0x125009 / 0x125010 | 136 | word 56 | no channel transmitted (native: channel 1 only) |
| PTZ_STATUS | Device | 0x11152e | 80 | item | condition = channel (4 bytes); tail BE32 count + channel |
| LIMITCFG | Device | 0x11304b / 0x11304c | 128 | item | condition 72 bytes (dwSize, channel); SET body: count, condition, structure with a BE16 size word |
| PRESETCFG | Device | 0x11301b | 48 | item 44 | condition 20 bytes (dwSize, channel); two float32 = BE16 / 1000 |
| PTZCRUISECFG | Device | 0x11301c | 1576 | item 1448 | condition 20 bytes (dwSize, channel) |

GetDeviceConfig replies are items: BE32 structure size, structure, BE32 status; the SDK
copies the status to the status list and returns TRUE whatever it is (`item_status`).

### GetSTDConfig identifiers (second capture)

With a 4-byte channel condition the SDK sends ONE ISAPI request through the 0x117000
tunnel (same tail form as `camera_native_stdxml`): PTZ_CAPABILITIES
`/ISAPI/PTZCtrl/channels/<ch>/capabilities`, POSITION `/ISAPI/Compass/channels/<ch>/workMode`,
PTZTRACKSTATUS `.../trackStatus`, PTZABSOLUTEEX(_CAPABILITIES) `.../absoluteEx(/capabilities)`,
CRUISE_CAPABILITIES/INFO `.../cruise(/capabilities)`, PTZ_NOTIFICATION
`/ISAPI/Event/triggers/facedetection-<ch>/notifications` (no header channel). SETs use
0x117001 with an XML body the SDK builds from the structure (SET_PTZ_NOTIFICATION reads
first). `camera_native_ptz_std.read_xml` sends the GET and returns the XML payload; it
does not convert it into the SDK structure.

## Deliberate differences from the SDK

* A start never keeps moving: `dwStop=0`, RUN_SEQ (37) and RUN_CRUISE (36) become a
  bounded run (0.1..0.5 s) followed by the stop on an independent bounded socket. The
  SDK keeps moving until the caller stops.
* Arguments the SDK forwards unchecked are refused locally: unknown PTZ commands,
  speed 0/8, preset 0/301, cruise values outside the documented ranges, track commands
  37/43/47, 3D rectangles outside 0..255, cruise route 0/33, position id > 255.
* GET/SET_CRUISE: the SDK ignores lChannel; native accepts only channel 1.
* GetPTZProtocol: byRes is returned zeroed (the SDK leaves the caller's bytes).
  GetPTZProtocol_Ex with a count above 200 is refused (the SDK output is incoherent).
* `_EX` starts (dwStop=0, RUN_SEQ, RUN_CRUISE) are bounded like the others: the stop is
  sent on the preview socket (SDK form) and then confirmed with the `_Other` stop on the
  independent emergency socket, because nothing on the preview socket is acknowledged.
* Undocumented structures: replies of another size than the canonical one are refused
  even where the SDK accepts them (OSD, power-off memory, lock, audio limit), the
  structure dwSize must be the measured size (the SDK refuses others locally too).
* Only the reply the SDK accepts on the fake device (status 1, fourth word 0, no data)
  counts as an ACK for the new actuation commands. A different reply, a timeout or a
  closed connection is reported as unconfirmed and never retried (except the stop).
* SET_PRESET_NAME: the request matches the SDK, but the guarded write refuses to send
  because GET_PRESET_NAME has no measured form (no revision check, no re-read).
* `camera_native_ptz.PTZ.position` now sends the SDK form of GET_PTZPOS (channel at
  header bytes 30:32). The October physical read used 0 there; the real-camera answer
  to the SDK form is the one the SDK itself received in October.

## Not done / unverified

* No physical check of anything in this family. In October the first camera rejected the
  legacy stop, PTZPOS SET was acknowledged without observed movement and the PTZPOS read
  did not follow ONVIF motion (`docs/ptz-snapshot-audit.json`).
* Camera replies for every function added here are unknown; the accepted shapes are the
  SDK's, not a camera's.
* Still `not_done` (reasons per name in the coverage file): GET_PRESET_NAME (call shape
  found, reply shape not: non-empty replies failed with error 6/43 and the bench process
  ended with heap corruption), PTZLOCKINFO (no call shape found by the scans),
  SET_POSITION, SET_PTZABSOLUTEEX and SET_PTZ_NOTIFICATION (XML serialization not
  reproduced; NOTIFICATION also reads first).
* GetSTDConfig GETs are `implemented_loopback`: request SDK-compared, XML returned
  without the SDK's structure conversion.
* Not applicable to the owner's cameras (concrete reasons in the coverage file):
  zero-channel zoom, wiper, focusing state, zoom linkage, parking-lamp state.

## Re-running the capture

```
python tools/ptz_sdk_capture.py --sdk-dir <folder with HCNetSDK.dll outside the repo>
python tools/ptz_sdk_capture_extended.py capture --sdk-dir <same folder>
python tools/ptz_sdk_capture_extended.py generate
python -W ignore -m unittest test_native_ptz_sdk_contract test_native_ptz_measured test_native_ptz_api
```

The script prints `NOT CAPTURED` and exits 0 when the SDK refuses the synthetic login.
It never contacts a camera: motion commands reach only the fake device on 127.0.0.1.
