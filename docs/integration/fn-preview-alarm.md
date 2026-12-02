# Remaining preview, client-render, alarm, serial, audio and playback functions

Status on 2026-11-27: **private candidates, no production route uses them, nothing was sent
to a camera.** Every wire fact was measured with the original HCNetSDK V6.1.9.4 (Windows
x64) against loopback fake devices of `tools/sdk_oracle.py` with synthetic data:
`tools/fn_preview_alarm_sdk_capture.py --sdk-dir <SDK folder> [--with-rearm]` writes
`test_fn_preview_alarm_sdk_fixtures.json`, compared by `test_native_fn_preview_alarm.py`
(which also runs the native code on loopback peers). Black-box only: reply-size scans,
one-byte perturbation, marker values and slow byte-by-byte sends to see how many bytes the
SDK reads before it resets a connection. UDP was sent to 127.0.0.1 only; no multicast
datagram was ever sent. Coverage per name: `docs/coverage/fn_preview_alarm.json` (64 names).
The later functions (transparent parameters, VoiceRequest, response callbacks, local-output
playback, backup progress) were captured the same way by `tools/rest_functions_sdk_capture.py`
into `test_rest_functions_sdk_fixtures.json` (compared by `test_native_rest_functions.py`);
PreviewRequest, PlaybackRequest, the backup requests and SmartSearch_V40 by
`tools/devfam_functions_sdk_capture.py` (`test_devfam_sdk_fixtures.json`).

| Module | Content |
| --- | --- |
| `camera_native_preview_ext.py` | UDP/RTP/multicast RealPlay, RTSP-mode request texts, pause/restart, NPQ/secret-key/standard-callback stand-ins, Preview/PreviewOne/ClosePreview, SpringJPEGPicture |
| `camera_native_render_client.py` | client-side equivalents: sound mixer (OpenSound/CloseSound/Volume/SetAudioMode), video effects, draw callbacks, decode settings, playback ES adapter and capture, PTS clock |
| `camera_native_alarm_listen.py` | listen-mode push form and `PushListener`, legacy/V51 callbacks, AlarmSetupRequest, AlarmJoinedRecord, automatic re-arming |
| `camera_native_serial.py` | receive path of the transparent channel (type-20 frames), Get/SetTransparentParam |
| `camera_native_voicecom.py` | VoiceRequest (passive voice request, behind `_allow_audio_output`) |
| `camera_native_playback_rest.py` | PlayBackByTime_NEW, ClosePlayBack, InsertRecordLabel request bytes, local-output playback (LocDisplay), `PlaybackResponseCallbacks`, backup jobs (`BackupJob`) |

## Preview transports (`NET_DVR_RealPlay_V40`, `dwLinkMode`)

`byProtoType` changed nothing on the wire or in delivery.

| link | wire | accepted reply | data |
| --- | --- | --- | --- |
| 1 UDP, 3 RTP | OPEN `0x30001`, same tail as TCP | 16 + 52 bytes, device UDP port BE16 at body 50:52 (0 or shorter body -> SDK error 9, longer -> 43; bytes 0:50 not interpreted) | the SDK sends one datagram `55` from a new local port to device:port and delivers every datagram verbatim as `NET_DVR_STREAMDATA` (RTP headers kept in mode 3); TCP stays open with heartbeat `0x30006` every 5 s; stop sends nothing |
| 2 multicast | OPEN `0x30002`, then GET `0x110000` (492 bytes) on a second connection | group = IPv4 at offset 340 of the network GET (0.0.0.0 -> error 160); UDP port = OPEN body bytes 46:48 (a plain ACK made the SDK bind an ephemeral port: refused natively) | datagrams on that socket verbatim (checked with loopback unicast only) |
| 4 RTP/RTSP | `0x20c04` tail `00000010 01 00...` (RTSP port query) | body 8..60 bytes, port BE16 at 4:6 | SDK RTSP client, texts below; data plane never reached a callback |
| 5 RTP/HTTP | none | local error 17 | |

RTSP texts (byte-exact builders `rtsp_describe/setup/play/teardown`): `DESCRIBE
rtsp://ip:port/mpeg4/ch01/main/av_stream` with `CSeq:0`, `Accept:application/sdp`,
`User-Agent:NKPlayer-1.00.00.081112`; after a 401 the same with `Authorization:Basic
base64(user:password)`; `SETUP <url>/<control>` with an empty `Authorization:Basic `,
`Transport:RTP/AVP/TCP;unicast;client_port=N-N+1;ssrc=0` (N grows by 2 per session from
20000); `PLAY` with `Session:` echoed and `Range:npt=0.000000-0.000000`; `TEARDOWN` with
`CSeq: 3` and `User-Agent: ` (note the spaces). The SDK needed a SDP with session-level
`a=control:*` and relative track control; with `interleaved=` in the SETUP reply it timed out
(error 424); with `server_port=` it opened a data connection and wrote the session number as
BE32. A later bench run (`tools/rest_functions_sdk_capture.py` section `rtsp_data_plane`,
44 cases) tried synthetic RTP carrying MPEG-PS packs or H.264 NAL units (with
`sprop-parameter-sets` and an IMKH v1.1 media header), framed with `$`, 16/32-bit lengths
or raw, SSRC 0x11223344 or 0x55667788, with an ACK before the data, delayed data, a late
`SetRealDataCallBack`, and UDP to the client port (the SDK binds no UDP socket): nothing
reached the data or standard callbacks. With `interleaved=` the SDK never sends PLAY.
`SetStandardDataCallBack` returns TRUE on an RTSP handle (FALSE/12 on TCP/UDP).
`RealPlaySpecial` sends the same `0x20c04` query and DESCRIBEs the caller's URL; its whole
RTSP session, ES delivery and data-callback re-multiplexing are reproduced and SDK-compared
in `camera_native_preview_ext` (see `docs/integration/playback.md`).

Calls on a TCP preview handle: `RealPlayPause`/`RealPlayRestart` TRUE, nothing sent, data
callback continues (display only); unknown handle 12. `GetNPQStat`/`SetNPQNotifyParam` FALSE,
error 0. `SetRealPlaySecretKey` -1/error 12 without a play window (TRUE with one), nothing
sent. `SetStandardDataCallBack(Ex)` FALSE/12 on TCP/UDP handles. `SetESCallBack` TRUE, no
callback for the synthetic stream. `SaveRealData` with an IMKH media header: FALSE, error 0,
empty file, no SYSHEAD callback (file layout still not observable).

Device calls: `NET_DVR_Preview` `0x30300`, `NET_DVR_PreviewOne` `0x3030d`,
`NET_DVR_ClosePreview` `0x111424`, one BE32 argument each; status 1 TRUE, 0/2/23/body/closed
-> 9/2/49/43/9 (native behind `_allow_control=True`). `PreviewRequest(user, value, request,
five output buffers)`: `0x30000` with a 48-byte tail, compared byte for byte (the 4-byte
client tick count, GetTickCount BE32, is written natively and excluded); a zeroed request
without the value argument is refused locally (17). After the empty positive ACK the SDK
returns TRUE (not a handle), resets the connection at once, opens no TCP or UDP socket and
delivers nothing to any callback: there is no media framing after the ACK. Its only output
is the request token, the client tick of the request, written little endian at offset 148
of the first output buffer (body 43, status 0/2/13/closed 9/2/23/9; NULL output pointers
fault). `preview_request` builds the packet, `send_preview_request` (behind
`_allow_control=True`) sends it once and returns the token.
`SetPreviewResponseCallBack` TRUE for any argument and never called back, also after an
accepted PreviewRequest (`PreviewResponseCallbacks`). `SpringJPEGPicture` `0x11130c`
tail channel, `00 14 01 00`, wPicSize, wPicQuality, 12 zero bytes; empty ACK TRUE with 0
bytes; every reply body tried failed with 43.

## Client-side functions

They send nothing to the device in the SDK. Python equivalents (no window, no sound card):
`SoundMixer` (exclusive mode 1 / shared mode 2, WORD volume, G.711 PES decoded to PCM16 for
the browser or any sink), `VideoEffects` (1..10 values, FFmpeg `eq`/`hue`; our mapping),
`draw_frame` (PIL drawing on a decoded frame for the draw callbacks), `DecodeSettings`
(buffer count, `-skip_frame bidir`), `es_adapter` (playback ES), `capture_playback_file`.
Windowless calls (`tools/rest_functions_sdk_capture.py` section `client_render_windowless`):
on a TCP preview handle and a playback handle opened without a play window, the only
mode the native side has, and on an unknown handle, the SDK sends nothing and answers:

| Call | Without a window | With a hidden local window (not reproduced) |
| --- | --- | --- |
| GetRealPlayerIndex / GetPlayBackPlayerIndex | -1, error 12 | PlayCtrl port 0 on its own handle kind |
| GetRealPlayOsdTime / GetPlayBackOsdTime | FALSE, 12, output untouched | FALSE, 502 (no decodable synthetic frame) |
| RefreshPlay | FALSE, 12 | FALSE, 12 (preview) / 502 (playback) |
| RealPlaySurfaceChanged | -1, 12 | -1, 12 |
| PlayBackSurfaceChanged | 0, error 0 on a playback handle; -1, 12 otherwise | -1, 12 |
| RenderPrivateData / Ex | FALSE, 12 | TRUE on preview; Ex (2, 0, 0) FALSE, 501 |

`camera_native_render_client.windowless` (and one wrapper per call) returns the windowless
answers. Beyond the SDK, `OsdClock` gives a PTS-anchored frame time (not the camera OSD:
the private time data is not decoded) and `private_data` extracts the private-stream
(0xBD) PES through `camera_native_stream_remux` without drawing.

## Handle-level calls on native handles (`tools/rest_functions_sdk_capture.py` section `handle_calls`)

Measured on TCP and UDP preview handles and a playback handle opened without a play
window (the only mode the native side has), on the same handles with a hidden local window
(not reproduced), and on an unknown handle. None of these calls sends anything.
`camera_native_preview_ext.handle_call(name, kind)` returns the windowless answers:

| Call | Preview (TCP/UDP) | Playback | Unknown |
| --- | --- | --- | --- |
| SetRealPlaySecretKey (types 0..3, any key) | -1, 12 | -1, 12 | -1, 12 |
| SetPlayBackSecretKey (types 0..3, any key) | -1, 12 | 0, error 0 | -1, 12 |
| PlaybackGetNPQStat (NULL structure: 0, 17) | 0, 12 | 0, error 0 | 0, 12 |
| PlaybackSetNPQNotifyParam (NULL: 0, 17) | 0, 12 | 0, 17 | 0, 12 |
| SetStandardDataCallBack / Ex | 0, 12 | 0, 12 | 0, 12 |
| SetTransparentDataCallBack | TRUE | 0, 12 | 0, 12 |
| SetESCallBack | TRUE, never called | 0, 12 | 0, 12 |

`SetTransparentDataCallBack(handle, callback, user)` on a preview handle is a data
callback: `callback(handle, 2, buffer, length, user)` received every byte of the stream
from the moment it was set, the IMKH header included as type 2 (received == sent).
`set_transparent_data_callback` does the same through the native handle's data callback.
`SetESCallBack` was never called on these handles, also for a PS stream with a program
stream map and synthetic H.264 NAL units. It IS called on a `RealPlaySpecial` handle whose
RTSP session carries one MPEG-PS pack per interleaved RTP packet (2026-12-01): that delivery
is reproduced by `camera_native_preview_ext.EsDelivery` and SDK-compared byte for byte
(section `es_callback` of tools/rest_functions_sdk_capture.py, test_native_p1_rest.py).

## Alarm

**Listen-mode push** (`StartListen_V30`): one frame per connection, all little endian:
size (>= 12; smaller or big endian -> reset after 4 bytes), a word whose high 16 bits select
the kind, a 124-byte header (8 version, 12 name[32], 44 serial[48], 92 IPv4, 116 port,
118 MAC[6]) and records; the SDK reads exactly `size` bytes, calls back, resets the
connection, never replies. Selector -> lCommand: 3 -> `COMM_ALARM` (24-byte LE records,
channel bits 1..16), 0x12 -> `COMM_ALARM_V30` (100-byte records = arming payload),
0x81 -> `COMM_ALARM_ALARMHOST` (132), pass-through 4/0x14 -> 0x1500, 0x98 -> 0x4993,
0xa3 -> 0x4996, 0xa4 -> 0x6121; others delivered by the SDK (2, 5, 0x18, 0x19, 0x1e,
0x20..0x23, 0x80, 0x8c, 0x92, 0xf5) are not converted natively. ALARMER: user-id flag 0,
lUserID -1, socket IP = peer; bytes 364..365 vary per connection (not reproduced).

**Callbacks:** legacy setters (`SetDVRMessCallBack` (cmd, ip, buf, len), `_EX` (cmd, user
id, ...), `_NEW` (+ port), `SetDVRMessageCallBack` (+ dwUser)) share the global slot with
V30/V31, last set wins; a V50/V51 slot overrides; V51 = V50 (0..15).

**AlarmSetupRequest:** `0x111020` + 32 zero bytes on a fresh session (after an arm/close in the
same session the SDK leaves a nonzero byte at tail offset 25; login byte 100 bit 4 -> `0x111021`,
byte 86 bit 7 -> transformed tail, both refused natively, see `docs/integration/alarm.md`), one-shot (TRUE then the SDK closes);
body 43, 0/2 -> 9/2, closed 10, NULL 17. **AlarmJoinedRecord:** `0x111208` + four BE32;
0/2/13/body/closed -> 9/2/23/43/10.

**Re-arming** (default reconnect settings): 35 s silence -> exception 0x8006 and new
arming, 0x8016 on success; refused -> retry every 5 s; closed without reply -> every 10 s;
heartbeats (type 2) keep the channel. `ReArmingAlarmChannel` reproduces it (opt-in).

## Serial receive

Device -> client on the transparent connection: `(BE 8+n, BE 20) + data`; delivered whole
(0..70,000 bytes, empty too); V40 callback channel = `dwSerialType`; V1 gets `dwUser`; other
types 0..63 (heartbeat 2, send-form mirror 1) dropped. A header announcing a huge size makes
the SDK wait for it (later frames lost); the native reader drops the connection above
`max_frame` (1 MiB).

Prototypes found black-box (every slot given a zeroed buffer, then slots replaced by
integers, sizes or NULL; the shapes that faulted were not called again):

- `GetTransparentParam(user, in, in_size, out, out_size)`: `0xff1111` + the input verbatim
  (0..70,000 bytes); the reply body is copied to `out` (empty ACK: 0 bytes, TRUE); body
  longer than `out_size` 43; status 0/2/13/closed 9/2/23/9; `out_size` 0 or NULL `out` 17.
- `SetTransparentParam(user, in, in_size)`: `0xff2222` + the input verbatim (size 0 or
  NULL 17, nothing sent); only the empty ACK is TRUE, any body 43 (native behind
  `_allow_write=True`).
- `SetTransparentDataCallBack`: FALSE/12 for every handle the bench can open (login id,
  RS-485 `SerialStart` handle, VoiceRequest result) and every argument order: left not done.
- `VoiceRequest(user, request)`: `0x111030` on a short connection, 32-byte tail = byte 0,
  27 zero bytes, the LE WORD at offset 148 sent big endian, 2 zero bytes; TRUE on the empty
  ACK, body 43, 0/2/13/closed 9/2/23/9, NULL 17; no audio flows on that connection.
- `SetVoiceResponseCallBack`: TRUE for any arguments, never called back.

## Playback

`PlayBackByTime_NEW(user, channel, start, stop, a, b)`: `0x3010c`, 60-byte tail (channel,
two NET_DVR_TIME as BE32 words, a, b): the earlier "varying" bytes are the 5th and 6th
arguments. `ClosePlayBack(user, value)`: `0x111430` + BE32; 0/2/23/body/closed ->
9/2/49/43/9, unknown user 47. `InsertRecordLabel`: on the playback connection `0x111156`
= random GUID v4 (Windows byte order) + RECORD_LABEL fields, then `0x111154` = same GUID +
20 zero bytes; byte-identical builder, no sender (reply handling on the media connection
not measured).

`PlaybackRequest(user, request)`: byte 0 selects the form, `0x30101` (152-byte tail) or
`0x30102` (104-byte tail), both compared (client tick excluded and written natively). As
PreviewRequest it returns TRUE, resets the connection right after the ACK and delivers no
media; the token (client tick, little endian) is written into the caller's structure at
offset 252. `camera_native_playback_rest.playback_request` sends it once (behind
`_allow_control=True`) and returns the token;
`SetPlaybackResponseCallBack` TRUE for anything and never called back
(`PlaybackResponseCallbacks`). Backups: see `docs/integration/playback.md`.

**Local-output playback** (the device's own video output; native behind
`_allow_control=True`, one short connection per call, no handle): status 1 without body
TRUE, body 43, status 0/2/13/closed 9/2/23/9, unknown user 47.

| SDK API | Wire | Tail / local checks |
| --- | --- | --- |
| PlayBackByNameLocDisplay(user, name) | `0x30301` | the name bytes up to the NUL (0..1000 bytes and an unterminated 8 KiB buffer sent whole); NULL 17 |
| PlayBackByTimeLocDisplay(user, channel, start, stop) | `0x30301` | channel BE32 + start + stop (six BE32 words each); 17 unless real Gregorian dates (29 February only in leap years), hour 0..24, minute/second 0..59, stop >= start in time order; any year and channel |
| PlayControlLocDisplay(user, code) | `0x30303`, `0x30304`, `0x30306`, `0x30305`, `0x30308`, `0x30307` | codes 5, 6, 7, 8, 18, 19 only, no tail; every other code 0..255 (and large values) 17 |
| StopLocDisplayPlay(user) | `0x3030b` | no tail |

The native time form takes `datetime` values (stop >= start), so hour 24 is never sent.

## Read-only physical procedure (prepared, NOT executed)

Only after the owner's go-ahead and after the write test in progress has ended, one camera
at a time: (1) native UDP preview (`real_play_udp`, link 1) for 20 s on the sub stream,
recording whether the camera answers the 52-byte form and sends datagrams to the punched
port; (2) the same for the SDK with `dwLinkMode=1`, comparing first datagrams; (3) RTSP mode
4 with the SDK only, capturing the SETUP reply transport and the data connection framing.
No arming, listen push, serial, label or control call is part of it.

## What remains

UDP/multicast/RTSP data on real cameras; RTSP data plane; NPQ; stream decryption; the
private OSD time and intelligent data formats; listen selectors without conversion;
InsertRecordLabel replies; SetTransparentDataCallBack (no handle accepted); where a device
sends media after PreviewRequest/PlaybackRequest (passive mode, nothing flows on the request
connection); the client-side window functions (player index, refresh,
surfaces, private data); the other playback items listed in `docs/coverage/playback.json`.
