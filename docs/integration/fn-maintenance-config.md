<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Remaining maintenance / config / runtime / session / ability FUNCTIONS (HCNetSDK V6.1.9.4)

Status on 2026-11-28: **native equivalents written and compared with the original SDK on a
synthetic loopback bench only.** No camera or other device was contacted; the runtime modules
never load the DLL; production still uses the SDK; nothing in `camera_control`, the HTTP routes
or the workers imports these modules. Per-name status: `docs/coverage/fn_maintenance_config.json`
(87 functions that were `not_done`; after round 7: 55 `sdk_compared`, 3 `implemented_loopback`,
20 `client_side_python_equivalent`, 9 still `not_done` with the exact blocker).

## Files

| File | Content |
| --- | --- |
| `camera_native_fn_logs.py` | FindDVRLog/_V30/_V50, FindNextLog/_V30/_V50, FindLogClose/_V30: request tails, local refusals, 25/27/26 block stream, NET_DVR_LOG/_V30/_V50 views, end codes |
| `camera_native_fn_files.py` | Get/SetConfigFile(_EX/_V30), upgrade (legacy/adapter form + state words), Upgrade_V50, UploadFile_V40 request table and type-3 stream, StartDownload requests and data flow (`download`, `DownloadProgress`), DownloadControl local contract, StartDownloadFile/StartUploadFile with progress/state/stop (`FileTransfer`, round 7) |
| `camera_native_fn_device.py` | legacy GetDVRWorkState, GetUpnpNatState, Get/SetRtspConfig, GetDeviceStatus(1618), Get/SetVideoEffect, CustomConfig, Start/StopManualRecord, e-mail and network-flow tests, StartGetDevState (NET_DVR_WORKSTATE_V40 and poller), FormatDisk/_V50 with progress, RemoteControl (measured commands), GetSadpInfoList/UpdateSadpInfo, ActivateDevice |
| `camera_native_fn_std.py` | Get/SetSTDConfig, STDControl, GetSTDAbility in XML data type over the STDXML tunnel; `write_result` turns every device refusal of Set/Control into `StdError` |
| `camera_native_fn_runtime.py` | GetLastErrorModelCode, SetLogPrintAction, SetDevXmlLen (user check), SetSDKSecretKey, SetSimAbilityPath, IsSupport, SetShowMode, SetDVRMessage, ReleaseSDKMemPool, LoadAllCom, LoadAdditionalLib, CommandDevice |
| `camera_native_fn_common.py` | shared errors, opt-in check and segment decoder of the `camera_native_fn_*` candidates |
| `camera_native_fn_layouts.py` | GENERATED (`tools/fn_maintenance_sdk_capture.py generate`): reply views, STD command table (612 commands), upload (30) and download (37) type tables, byte maps (WORKSTATE_V40, SADP_LIST, SADP_UPDATE), RemoteControl command table |
| `tools/fn_maintenance_sdk_capture.py` | owner-run capture (`capture`, `generate`, `compare`), loopback only |
| `test_fn_maintenance_sdk_fixtures.json` | capture output, synthetic only (auth word, client MAC and RSA keys of the SDK never recorded) |
| `test_native_fn_maintenance.py` | comparisons with the fixture and guarded-sender checks on in-memory fakes, no DLL, no socket |

## How it was measured

`tools/fn_maintenance_sdk_capture.py capture --sdk-dir <SDK copy outside the repo>` logs the
original SDK in to the `tools/sdk_oracle.py` fake device on 127.0.0.1 (synthetic login) and runs
each case in its own child process. The fake device can also record raw streams sent after (or,
for SetConfigFile, before) its answer. Techniques: argument scans until the SDK stops answering
error 17, one-byte perturbation of input structures, reply-size scans (error 6 below and 43 above
the accepted size), index patterns mapping every reply byte to the SDK output structure
(`tools/maintenance_sdk_capture.infer`), random and all-0xFF bodies to check each map, and
scripted reply sequences for state machines. The STD table comes from a dwCommand scan 0..15999
of the four STD functions (three values crashed the SDK and are skipped), then a channel check
with conditions 1, 2 and 37. Compared: tails, sizes, command and family words, header bytes
30:32; the auth word and the client MAC at 24:30 are bench-specific (see `tools/sdk_oracle.py`).

## Main findings

- **Log search**: 0x30e00 (FindDVRLog) / 0x111000 (_V30, _V50) / 0x111001 (bOnlySmart);
  56-byte tail of BE words; mode 0/2 send 0xFFFF types, 0 means "any" in modes 1/3; modes 0/1 send
  1970-01-01 .. 2150-01-01 and ignore the pointers; times are checked with the Gregorian calendar,
  24:00:00 accepted, start <= stop. Reply: blocks 25/27/26, 68-byte (old) or 4,492-byte entries
  after a BE32 word; time is a BE32 Unix time decoded as UTC; information bytes copied only when
  their length is <= 4,400. The search ends with 1003 when a data block had a nonzero first word
  and entries, else 1001.
- **Configuration file**: read 0x20a00 -> one frame with the file; write 0x20a01 + BE32 length,
  and the SDK streams the file right after the request, before any answer.
- **Upgrade**: Upgrade first sends 0x113028 and 0x11124c; on status 13 it falls back to
  0x111163 + 0x30b00 (Upgrade_V40 type 1 / AdapterUpgrade: 0x111163 + 0x30b01); after the ACK the
  stream is BE32(length + 4) + file; one end block gives the state (kind 1 -> success/100).
- **Upload/download**: UploadFile_V40 maps 30 types to wire commands with six tail forms (file
  base name truncated to 36 or 64 bytes, size, input DWORD); type 3 streams BE32 length + file.
  StartDownload maps 37 types (no tail or the BE32 input DWORD). Download data flow (second
  pass): the start reply is a status-1 frame whose body begins with the BE32 total size (4..512
  bytes accepted, 1,024 -> 43; status 13 -> 23, 0 -> 9; an empty body followed by data crashed
  the SDK); type-20 blocks are appended to the file; GetDownloadState progress = received * 100
  // total, not capped (150 seen); end 21 -> 1, 22/25 -> 3, 23/24/26 ignored, others -> 4, close
  -> 3. Replayed on all 37 types: identical except type 23 (no data written: refused natively)
  and 25/26/29 (end 22 resets the progress to 0). DownloadControl kind 1 (speed limit) is
  accepted locally without traffic; other kinds -> 12.
- **Disk format**: FormatDisk_V50(lUserID, NET_DVR_FORMAT_HDD*) sends the LE32 at offset 4 as
  the BE32 tail of 0x30c00. GetFormatProgress starts at (-1, 0, 0); block 28 = BE32 disk and
  position, state 0; block 29 = position 100, state 1 (final); other kinds or close -> state 2.
- **Device state**: StartGetDevState polls 0x111070; the reply body (<= 2,048 bytes,
  zero-padded) maps byte for byte onto NET_DVR_WORKSTATE_V40 (490,264 bytes, zero unmapped
  bytes on a one-channel synthetic login); status 13 or close -> NULL to the callback.
- **GetDeviceStatus(1618)**: the 4 bytes at 48:52 that were unexplained are `(float)BE32 /
  1000.0f` of the same body offset.
- **SADP**: GetSadpInfoList fills NET_DVR_SADP_INFO_LIST (dwSize 244,748, LE16 count, 256
  entries of 956 bytes) from 256-byte wire entries; UpdateSadpInfo sends 0x1110e7 with a
  360-byte tail whose first 128 bytes are the base64 of the credential C string (first 12 bytes).
- **RemoteControl**: a dwCommand scan 0..65535 found 25 commands that send one request (and 7000
  that answers TRUE with none); for most the SDK reads the input structure regardless of the
  declared length. 22 are reproduced byte for byte (`REMOTE_CONTROL`; the header channel is the
  LE16 at structure offset 4 for 4175/20004 and 0 for 23000). Replies: ACK -> TRUE, status 0 -> 9, 2 -> 2, 13 -> 23, close -> 9 (20005:
  status 13 -> TRUE, the rest -> 7; 9032: a reply body -> 43). CommandDevice answered 12 or 17
  for every dwCommand 0..65535 without a request.
- **Upgrade_V50**: dwUpgradeType at offset 0, file name pointer at 8; types 0/1 = Upgrade_V40.
  Newer form (0x11124d after an acknowledged 0x11124c): the SDK sends one chunk BE32(1028) +
  file[40:1064] after the first device block and nothing more on the bench.
- **STD functions**: an SDK-side table dwCommand -> ISAPI request line, sent through the STDXML
  tunnel (Get/Ability 0x117000, Set/Control 0x117001 whatever the HTTP method); the condition
  DWORD is the channel (path and, for most per-channel commands, header bytes 30:32 with family
  0x63000002). XML data type is reproduced; the structure data type (XML <-> NET_DVR_* conversion
  per command) is not.
- **ActivateDevice**: two session-less 0x117100 packets: the client's RSA public key, then
  AES-128-ECB(key, password padded to 16) where the key is the RSA-encrypted 16 bytes of the
  device answer (zero key without an answer).
- **Video effect**: 1..10 scale; SET table 0/1 -> 0, 2..9 -> 25,50,75,100,128,160,192,224,
  10+ -> 255; GET thresholds are the same values.
- **Runtime**: see the table in `camera_native_fn_runtime.py` (e.g. GetLastErrorModelCode
  answers FALSE with zeros; SetShowMode accepts 0/1; IsSupport depends on the PC's graphics).

## Rules of the senders

Writes need `_allow_write=True`, destructive operations (configuration upload, upgrade, RTSP
port, activation) `_allow_destructive=True`; the keyword is checked before any argument or I/O.
One request per connection, never retried; only the exact positive ACK counts as accepted; other
completions raise `UnmeasuredReply`/`CommandUncertain`-like errors ("re-read before retrying").
Measured header-only statuses carry the SDK error (`sdk_error`). Unknown shapes fail closed,
stricter than the SDK where noted (log search: no ACK with body, no padded short entry, EOF before
the end block is an error instead of an endless 1002).

## What remains not done, and why

Round 11 ter (2026-12-01), last error primed before every call, one fresh process per crashing form:

- **CommandDevice is now compared** (`RuntimeExtras.command_device`).
  - The SDK returns FALSE and never sets the last error: a primed 12 or 17 stays, 3 after
    Cleanup.
  - This holds for every dwCommand 0..65535 (in/out 1024/4096, also 0/0, 4/4, 1024/65536), any
    user id (valid, -1, unknown, none), NULL buffers, with or without the ISAPI login bit.
  - Nothing is sent, and buffers placed right before a guard page are never touched.
  - The "error 0 / 17 / 43" of the earlier rounds were last errors left by previous calls.
- **IsSupport**: 0xFFFFFFFF with error 3 before NET_DVR_Init and after Cleanup; `is_support()`
  now reproduces that (case `local`, row IsSupport_after_cleanup). The initialised 0x1FF stays a
  property of this PC's CPU and graphics stack, not an SDK constant: not reproduced.
- **Get/SetOverlayFontPath**: still not done, with buffers right before a guard page, Set then
  Get, and after LoadAllCom, SetShowMode or a login. The same form alternates FALSE / error 0
  and access violations (reading 0xFFFFFFFFFFFFFFFF or writing to unrelated addresses, never at
  the guard page). That is uninitialised internal state, not a size or order rule.

Round 9 (2026-11-30): Get/SetAlarmSubscribe with kind-166 replies carrying ResponseStatus
(statusCode 1), SubscribeEventResponse (id 1) or SubscribeEvent XML in eight layouts, and a
status-1 block followed by a second block of 26 kinds: the SDK kept waiting (error 10); a second
166 block makes it take the BE32 at payload offset 8 as the error. StopUpgrade has no handle to
work on with the ISAPI login (StartUpgrade fails with 9 there). OverlayFontPath and IsSupport:
no new form; the measured blockers stand.

Round 8 (2026-11-28):

- **FindDVRLog_V30/_V50 under load** (physical check: the native search timed out after the ACK, or
  returned 0 entries with 1001 while the SDK had 43). Bench (case `log_timing`): FindNextLog_V30
  keeps answering 1002 and then returns every entry after pauses of 5..30 s after the ACK and
  between blocks, and after 60/120/200 s before the first block (exploration); no SDK timeout
  was reached and the SDK never repeats the request; an empty search ends with 1001 on both
  sides. The native search now waits `LOG_SEARCH_IDLE` = 200 s of silence (`device.wire(idle=...)`,
  only for this path; the session deadline still bounds the search). The "0 entries / 1001"
  result is most likely the camera answering empty while the previous, timed-out native search
  was still running on its side: the stream decoding of an empty search is identical.
- **Stop/Close contracts** (case `stop_contracts`): StopDownload, UploadClose, CloseFormatHandle,
  StopEmailTest, StopDownloadFile, StopUploadFile all answer TRUE (0) once, then FALSE with 12,
  FALSE 12 on a bad handle, send nothing and leave the connection open for at least 5 s.
  StopDownloadFile/StopUploadFile are now `sdk_compared` (FileTransfer.stop); the others stay
  client_side_python_equivalent (the native transfer has no handle after it returns).
- On the ISAPI login: SetupAlarmChan_V50 with a SubscribeEvent XML sends
  `POST /ISAPI/Event/notification/subscribeEvent`; Get/SetAlarmSubscribe on that handle still
  answer FALSE/0 without a request; StopUpgrade answers 189.


Round 7 (2026-11-28): 9 of the 87 names `not_done`. The new lever was the SDK's **ISAPI login
mode** (`byLoginMode` 1 on NET_DVR_Login_V40) against a loopback HTTP fake: the SDK asks
`/ISAPI/Security/sessionLogin/capabilities`, posts `/ISAPI/Security/sessionLogin` (accepted when
the answer carries a `sessionID`) and then reads a series of ISAPI resources. On that login a
0x01-filled structure of exactly 416 bytes made StartDownloadFile/StartUploadFile answer 35
(file error) instead of 17, which no private-login probe had shown; one-byte perturbation then
gave the layout, and everything was measured again on the private login (case `file_transfer`):

- **StartDownloadFile / StartUploadFile** (`sdk_compared`, `camera_native_fn_files`
  `start_download_file` / `start_upload_file` / `FileTransfer`): structure LE32 dwSize = 416,
  byte 4 mode (download 1 = local file, 2 = no local file; upload 1), byte 5 = 1, byte 6 file
  number, byte 7 extra byte, NUL-terminated path at 8; other values -> 17, a missing file or
  folder -> 35. Requests 0x11124a + BE32 number, and 0x111249 + 36-byte tail (number, extra, 0,
  the file bytes 22..27 as BE16 + BE32 = WAVE channels and sample rate, 20 zeros, BE32 size): the
  same wire commands as StartDownloadAudio/StartUploadAudio. Download: start reply status 1 with
  a body of up to 32 bytes, total = BE32 at offset 28; kind-20 data blocks, kind 5 = end. Upload:
  bodyless ACK, then each kind-3 block from the device pulls BE32 (4 + n) + n <= 1024 file bytes;
  kind 5 = success, 4 = failure. Header-only statuses 0/2/3/13/23 -> 9/2/1/23/49.
- **Get*FileProgress / Get*FileState** (`sdk_compared`): returned values; progress is the SDK's
  32-bit `((done * 100) mod 2**32) // total` read as a signed LONG (46 MB download -> 6, 25 MB
  with total 1 -> -1778384896, 45 MB upload -> 2). **Stop*File** (`client_side_python_equivalent`):
  TRUE once, then 12.
- Download mode 2 is accepted by the SDK but its data destination was not found: refused natively.
- **CloseUploadHandle** (round 18, 2026-12-01): 12 on every transfer handle above; it closes
  PicUpload handles, which now have a native sender (`camera_native_upload.PicUpload`): TRUE in
  every phase, nothing sent, the connection reset, the handle released (then 12 everywhere).
  `PicUpload.close_upload_handle` is compared (section `close_upload_handle`,
  `test_native_files_closing.py`): `sdk_compared`.
- **GetDownloadStateInfo** stays `not_done`: FALSE/0 on StartDownload handles (every dwSize, any
  device block kind 0..63), 12 on every other handle kind tried. Round 18: with exact buffers on a
  guard page during an active transfer it never reads or writes past the structure; with dwSize
  140 it zeroes exactly 140 bytes and still answers FALSE/0 (all 37 download types).
- The ISAPI login changed nothing for the other seven: StopUpgrade answers 189; CommandDevice and
  Get/SetAlarmSubscribe answer FALSE with error 0 and send no HTTP request (the alarm channel is
  `GET /ISAPI/Event/notification/alertStream`, also tried with a multipart answer); IsSupport and
  the overlay-font functions are local. Their blockers now say "exhausted at the bench (rounds 1-7)".
- The ISAPI fake device was exploration only (not in the repository); the fixture holds the
  private-login measurements. Possible follow-up for the audio family: the same end block (5)
  and total offset (28 of a 32-byte start body) may complete StartUploadAudio/StartDownloadAudio.

Round 6 (2026-11-27): still 17 of the 87 names `not_done`, now marked **exhausted at the
bench** in their blockers. SDK state did not change the StartDownloadFile/StartUploadFile 17
(SetSDKLocalCfg and SetSDKInitCfg types 0..63 with zero, 1-filled and work-folder buffers, a real
source file and writable folder, every login-info byte set in turn to ten small device-type
values); StopUpgrade sent while the StartUpgrade connection was open gave 17/43/23 and nothing
arrived on that connection; CommandDevice with the alarm channel armed, on the user id and on the
alarm handle: FALSE, error 0, nothing sent. A further step needs a real device trace or vendor
documentation.

Fifth pass (2026-11-27): still 17 of the 87 names `not_done`; only negative results, now in
the blockers. StartDownloadFile/StartUploadFile: the file path as char* (with a type 0..255,
beside a structure in either order), {dwSize, type, path pointer} structures in four layouts,
STD-like in/out buffer structures, each with a plain, ISAPI-bit and all-0xFF login: 17 every
time (about 45,000 calls each). StopUpgrade: tunnel-shaped bodies, an echo of the structure and
progress words -> 43. CommandDevice: ISAPI request lines as input with every bit of login bytes
100..105: FALSE, error 0, no request. GetOverlayFontPath: even the (buffer, length) form crashed
in 21 of 24 fresh processes, so there is no stable result to reproduce. IsSupport: the stable
0x1FF describes this PC's CPU/DirectDraw support for the vendor renderer; no native equivalent.

Fourth pass (2026-11-27): 17 of the 87 names were still `not_done`.

- **Legacy UploadFile** (`sdk_compared`, `legacy_upload`): the result depends on the type, not
  on the file (four contents tried): type 25 sends 0x11619f without a tail and without reading
  the file and streams nothing; end block 1 -> state 1, 2 -> 3; 26 types -> 35, others -> 17.
- Negative results now in the blockers: StartDownloadFile/StartUploadFile stay 17 with patched
  login capabilities, a type DWORD at 4, the structure as first argument and NULL tails;
  StopUpgrade stays FALSE after a successful StartUpgrade; 38 more kind-166 layouts leave
  GetAlarmSubscribe waiting; SetOverlayFontPath crashes move with uninitialised argument
  registers (render state not set up on the bench).

Third pass (2026-11-27): 18 of the 87 names were still `not_done`. New since the second pass:

- **StartUpgrade** (`sdk_compared`, `start_upgrade` in camera_native_fn_files): a dwSize scan
  found the only accepted size, 56 (others 6); request 0x1119cb with a 56-byte tail (BE32 56,
  DWORDs at 4 and 8 as BE32, zeros); replies 13 -> 23, 0 -> 9, 2 -> 2, 23 -> 49, close -> 9.
  StopUpgrade(lUserID, struct*) sends the same command (tail rebuilt by `stop_upgrade_tail`)
  but no reply made it TRUE (ACK -> 12, any body -> 43): still `not_done`. Round 18: a zero
  DWORD at 4 is sent too; during an Upgrade_V40 transfer StopUpgrade goes out on its own
  connection and the transfer goes on (CloseUpgradeHandle stops it). The header-only
  status -> SDK error table measured on it is in the fixture (`start_upgrade.stop_upgrade`).
- **UploadSend** (`sdk_compared`): NET_DVR_SEND_PARAM_IN = data pointer at 0, length at 8;
  each call puts BE32 length + data on the upload connection before the file stream (27 types).
  **GetUploadResult** (`sdk_compared`): 384 or 652 -> buffer zeroed, other sizes >= 500 -> 240
  zero bytes, below 500 -> 17; content always zero on the bench.
- **SetDevXmlLen** (`client_side_python_equivalent`): (lUserID, length); when length & 0xFFFF
  is 0 the four STD functions fail locally with 23 (camera_native_fn_std `dev_xml_len`).
  **SetSDKSecretKey** (`client_side_python_equivalent`): type 0 + key -> TRUE (needs a login),
  type < 0 -> 17, type >= 1 -> 12, nothing sent.
- Still open with measured blockers: StartDownloadFile/StartUploadFile (17 for every dwSize
  0..65536 and fill), hence their progress/state/stop/close functions and GetDownloadStateInfo;
  legacy UploadFile; StopUpgrade; CommandDevice (with the ISAPI bit: FALSE with error 0 or 43 for
  every dwCommand, no request); Get/SetAlarmSubscribe (success form of the kind-166 answer not
  found); IsSupport (vendor render capability bits, no native render path); Get/SetOverlayFontPath
  (SetOverlayFontPath crashed for every form).

Second pass (2026-11-27): 23 of the 87 names were still `not_done`.

- *DownloadFile* family (StartDownloadFile, GetDownloadFileProgress/State, StopDownloadFile,
  GetDownloadStateInfo): StartDownloadFile takes a structure pointer, but zero and
  pointer-filled structures up to 2 KB answer 17 without a request; GetDownloadStateInfo on a
  StartDownload handle answers FALSE with error 0. No handle, so nothing behind it is measurable.
- Upload family (StartUploadFile and its progress/state/stop/close, UploadSend, GetUploadResult,
  legacy UploadFile): StartUploadFile answers 17 to the same probes; GetUploadResult answers 17
  on a type-3 UploadFile_V40 handle; the legacy UploadFile file-type check is not mapped.
- StartUpgrade/StopUpgrade: every structure tried gives local error 6 without a request.
- The newer upgrade form after an acknowledged 0x11124c: only the first chunk is known
  (Upgrade, Upgrade_V40 type 0 and Upgrade_V50 type 0 refuse it natively).
- CommandDevice: 12 or 17 for every dwCommand 0..65535 (43 for every form tried once the ISAPI
  capability bit below is set); RemoteControl commands 3213, 3402 and 6138 not reproduced.
- Get/SetAlarmSubscribe: the 23 is a capability check: login-info byte 102 bit 0x10 (found by a
  0xFF scan of every login byte, then a bit scan). With it the SDK sends `GET` (Get) or `PUT`
  (Set with length 0; any other length -> 43) `/ISAPI/Event/notification/subscribeEvent/0` as
  0x117000/0x117001 on the armed alarm connection (tail LE32 4, 4 zero bytes, request-line
  block; rebuilt by `alarm_subscribe_request`). The answer comes as an alarm-channel block of
  kind 166. Round 19 (2026-12-01, section `alarm_subscribe_status`): the block is read only with
  a payload of at least 28 bytes; a BE32 other than 1 at payload offset 8 then ends the call
  with an SDK error mapped from it (`ALARM_SUBSCRIBE_ERRORS`: 3 -> 1, 7 -> 4, 13 -> 23, ...;
  values outside the table pass through; the same for Get and Set), compared in
  `test_native_alarm_subscribe.py`; with 1 the SDK keeps waiting (error 10) for every follow-up
  tried (block kinds 0..255, 1600 status-1 layouts, request-mirroring payloads), so the success
  form is unknown and no sender exists.
- The same login-byte scan changes nothing for StartDownloadFile, StartUploadFile and
  StartUpgrade.
- pyEzvizApi (Apache-2.0, read-only copy) was consulted for these functions: it models only the
  DLL call shapes (FormatDisk/GetFormatProgress/CloseFormatHandle, SetupAlarmChan, STDXMLConfig)
  and confirms the GetFormatProgress state meaning used here (0 running, 1 done = 100, other =
  failure); it has no wire form for the functions still open. No code was taken from it.
- hiktools (MIT, read-only copy) was consulted as well. Its SADP modules describe the
  device-side discovery protocol (UDP 37020 and layer-2 SADP), not the HCNetSDK structures:
  GetSadpInfoList and UpdateSadpInfo are already `sdk_compared`, and active discovery would
  contact devices on the LAN (not done here; the discovery work belongs to its own session).
  Its firmware module gave the public digicap.dav layout (XOR-encoded 108-byte header, HKWS/HK20
  magic): synthetic files in that layout changed nothing, StartUpgrade still answers 6 and the
  newer Upgrade form still stops after the first chunk for any second device block of kind
  0..63 (exploration run, not in the fixture). No code was taken from it.
- Download types 23 (no data written by the SDK) and the end kinds other than 21/22 for types
  other than 1 are refused natively.
- SetDevXmlLen effect, SetSDKSecretKey accepted form, IsSupport (render stack),
  Get/SetOverlayFontPath (crash): see the coverage file.
- Long-connection RemoteConfig data flow (StartRemoteConfig/GetNext/Send/SendWithRecv) was not
  re-measured in this work; `camera_native_remote_config.LONG_CONNECTIONS` stays empty.

## Read-only physical procedure (not run)

With the owner's go-ahead and one camera at a time, the read-only parts can be confirmed with the
same comparison as `tools/physical_read_check.py`: native vs SDK for FindDVRLog_V30 (mode 0, the
first 20 entries), GetConfigFile_V30 (compare sha256 only, the file holds credentials),
GetUpnpNatState, GetRtspConfig, GetVideoEffect, GetDVRWorkState and GetSTDConfig in XML type for a
few commands of the table. No write, upgrade, upload, activation or test (e-mail/flow) may be
sent to a camera without a separate explicit go-ahead.

## Running

```
python tools/fn_maintenance_sdk_capture.py capture --sdk-dir <SDK folder outside the repo>
FN_STD_JOURNAL=<journal of the std_scan> python tools/fn_maintenance_sdk_capture.py capture --sdk-dir <...> --only std_channels
python tools/fn_maintenance_sdk_capture.py generate
python -W ignore -m unittest test_native_fn_maintenance
```
