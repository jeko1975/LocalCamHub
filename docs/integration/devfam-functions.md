# Device-family functions: face DB, VCA analytics, other devices (native)

Private native stand-ins for the HCNetSDK V6.1.9.4 functions of the families the owner's
cameras do not declare: `face_db`, `vca_analytics` and `other_device` of
`docs/sdk-api-inventory.json`. Nothing here is wired into production and nothing was
sent to a real device: **no device of these families exists to verify them**, so every
status below is a bench comparison with the original SDK, never a physical check.

- `camera_native_devfam.py`: generic engine (request serializer, reply / search-entry
  decoders, single-attempt transport, access guards). No production use.
- `camera_native_devfam_layouts.py`: GENERATED wire forms (only fully verified rows).
- `camera_native_devfam_vca.py`, `camera_native_devfam_face.py`,
  `camera_native_devfam_misc.py`: named wrappers per family (plus a few decoded fields
  for the VCA version, scene mode and behaviour parameters).
- `tools/devfam_functions_sdk_capture.py`: capture / generate / compare / coverage
  against the original SDK on the loopback bench (`tools/sdk_oracle.py`). Not part of
  the runtime package.
- `test_devfam_sdk_fixtures.json`: what the SDK did on 2026-11-27 for synthetic inputs
  and replies (no camera, no real data).
- `test_native_devfam.py`: fixture comparison, guards, loopback transports, coverage
  file. Never loads the SDK.
- Coverage: `docs/coverage/devfam_functions.json`. It also lists the functions of other
  families captured with the same engine: the backup family, PlaybackRequest,
  SmartSearch_V40 (playback) and PreviewRequest (preview); their native entry points are
  in `camera_native_playback_rest.py` and `camera_native_preview_ext.py`.

## How the SDK comparison was done

```
python tools/devfam_functions_sdk_capture.py capture --sdk-dir <SDK folder> [--only NAME,...] [--workers 6] [--out FILE]
python tools/devfam_functions_sdk_capture.py generate     # camera_native_devfam_layouts.py
python tools/devfam_functions_sdk_capture.py coverage     # docs/coverage/devfam_functions.json
python tools/devfam_functions_sdk_capture.py compare
```

Black-box only (no DLL code or data is read). One child process and one synthetic bench
login per function; an access violation inside the SDK is caught by ctypes and recorded.

1. **Argument shape.** Taken from the public function pages; where the SDK checks a
   structure size word, the word was scanned until the SDK stopped answering error 17
   (database 128, delete-database 76, face record 304, fast face record 320, block list
   744, fast block list 352, face-match picture 36, detect image 216). Structures the
   SDK does not check are passed as a large synthetic buffer.
2. **Request map.** Integer arguments (4 LE bytes each) + structure bytes form a virtual
   input. Three index patterns identify every input offset; each byte of request header
   30:32 + tail is mapped to the input byte it copies or to a constant (the learner of
   `tools/maintenance_sdk_capture.py`), then checked on three random inputs and an
   all-0xFF input. Compared: tail, size, command word, family word, bytes 30:32. Not
   compared: the auth word and header bytes 24:30 (bench-specific, see `sdk_oracle`).
3. **Range-checked integers.** When random integers are refused, the integer is probed
   with 0..64, 255, 256, 2^31-1, 2^31, 2^32-1 and placed from three accepted values.
   Example: the patrol index of Get/SetPatrolTrack is accepted up to 256 and only its
   low byte is sent (256 aliases patrol 0): the native side refuses 256.
4. **Pointer and buffer-length fields.** Random bytes there make the SDK fault
   (non-canonical address) or fail with error 41 (allocation): such 8-byte fields are
   found by bisection and kept zero. The native serializer refuses non-zero bytes there
   (`fixed`), so picture payloads referenced by pointer are never serialized.
5. **Reads.** The one accepted reply length is found (error 6 shorter, 43 longer; some
   structures need the BE32 length at offset 0), then the reply -> output-structure map
   is learned and checked; output bytes the SDK never writes are reported as zero.
6. **Searches.** The open request is mapped as above. Results: positive ACK, block 25,
   block 27 (BE32 count + entries, each starting with its BE32 length when the structure
   has a size word), block 26. The entry length is found by scanning; FindNext returns
   1000 per entry, then 1003; 1001 with no entries. The SDK sends no packet on close.
7. **Status replies.** Recorded for every function: header status 13 -> SDK error 23,
   status 0 -> 9 (reads), empty positive reply -> 6 (reads).
8. **Validated bytes.** Bytes the SDK range-checks (error 17) are found by setting each
   free byte to 0x00, 0xA5 and 0xFF; a refusal counts only when the same probe is refused
   three times (the bench sometimes loses a call: a byte once seen as validated, with 255
   of 256 values accepted, was a lost call). Accepted values are then listed one by one.
9. **Unions.** Where one input field selects a union (SmartSearch_V40: the byte at 76;
   SmartSearchPicture: the WORD at 148), the map is learned again for each listed
   selector value with the selector fixed; check inputs are generated per value. Values
   whose map has converted (not copied) bytes are refused natively before any send, and
   the checks record that the SDK accepted them while the native side refuses. A byte
   grid sent as bits (SmartSearch_V40 type 0) is checked on random, 0/1 and all-0xFF
   grids: output byte j is the OR of grid byte 8j+i shifted left by i.

## Access classes

Checked before any other argument:

- read (Get*, searches, DetectImage, GetFaceMatchPic): no opt-in;
- write (Set*, Add*, Update*, FastAdd*, panel lock / key mode, zero-channel turn-over,
  picture control): `_allow_write=True`;
- destructive (Delete*, DelBlockList, ClickKey, SendSms): `_allow_destructive=True`.

No request is retried. A write counts as accepted only on the exact positive ACK
(status 1, no payload); status 13 is a refusal (SDK error 23); any other answer or a
lost connection after the send is `CommandUncertain` ("re-read before retrying").

## Results

See `docs/coverage/devfam_functions.json` for the per-function evidence and blockers.
Of the 106 functions of the three families that were `not_done`, 53 are now
`sdk_compared` and 53 stay `not_done` with the exact blocker:

- compared with the SDK (45 generated wire forms + GetPicture_V30 + 7 next/close
  functions through their search): smart picture search (SmartSearchPicture, all four
  search types of its union, and its close), smart-search results (SearchNextInfo,
  through SmartSearch_V40), VCA version, VCA device work state, scene mode,
  behaviour parameter keys, VCA draw mode, position / patrol limit angles, patrol
  tracks; face / snapshot database add, update, delete, search and inquiry openings,
  FindDataBase and FindBlockList with their result entries (FindNextDataBase,
  FindNextBlockList) and closes, snapshot-picture searches (open and close), face
  records (add, fast add, update, delete), snapshot records (delete), block lists (add,
  fast add, update, delete); front-panel lock / unlock / key mode / key press,
  zero-channel turn-over, picture control, SMS content and send, dial parameters
  (read), device picture by name (GetPicture_V30);
- not done: position rules (the rule union is serialized per rule type with field
  conversions; only the type-independent part maps), replies with variable picture
  payloads (GetFaceMatchPic, FindMatchPicture, DetectImage, GetPictureModel,
  GetBlockListPicture, FindBackgroundPic), snapshot-picture result entries (an inner
  length field is validated), the DB search result / progress functions
  (StopSearchDB answers error 12 on those handles; the four Get*DBProgress replies are
  not measured), smart-picture result entries (FindNextSmartPicture writes nothing for
  synthetic entries), searches whose input shape was not found (FindFaceMatchAlarm,
  GetPicture_V50, GetSmsListInfo, SetDialParam), calibration (VerifyCalibration,
  VcalibUpgrade),
  upload / calibration / algorithm-debug / T1-test streams, EZVIZ cloud logins,
  IP-resolve-server queries and client-side listeners.

Fail-closed reply rules: a reply shorter than the structure that the SDK still
accepts (it does for GetBehaviorParamKey, GetDialParam, GetPatrolLimitAngle,
GetSmsContent, GetVCADrawMode, GetVcaDevWorkState) is refused natively without an
SDK error, because the SDK's partial fill is not mapped.

The other device families (NVR storage, decoders, access control, thermal, ITS, alarm
hosts, court recorders, capture cards) stay `not_applicable`: no capture was made for
them in this work.

## Resolve servers, EZVIZ and listeners (`tools/rest_functions_sdk_capture.py`)

- GetDVRIPByResolveSvr(_EX) and GetDVRNAMEByResolveSvr, against a loopback resolve server
  (section `resolve_server`): one TCP connection, all little endian. Request: LE32 size, 8
  zero bytes, command byte (1 by name/serial, 2 by address), then LE32 length + name (cut
  to 32 bytes) + LE32 length + serial + 4 zero bytes, or LE32 4 + IPv4. Reply: LE32 size,
  8 bytes, status byte (1 for command 1, 3 for command 2), 4 unused bytes, then IPv4 at
  17..20 and LE16 port at 21..22, or the name from 17 (at most 32 bytes). Other statuses
  give errors 9 / 29. After a failed binary exchange the SDK POSTs
  `/deviceService/queryDeviceInfoBySerial.do` (XML): not reproduced. Native:
  `camera_native_resolve.py`, compared in `test_native_resolve.py`.
- CreateOpenEzvizUser: TLS to the server at offset 0 / port at 132 of the login structure
  (a self-signed loopback certificate is accepted), POST to the URL at 136 with cmd=18691
  and the base64 of a 36-byte port-8000 request (command 0x610000) in transferXml: the
  login is tunnelled; the tunnel reply format was not found (errors 73 / 11). Not done.
- GetAddrInfoByServer: done in round 11 (see below). StartServer opens a UDP
  or TCP listener on the given loopback address, but a port-8000 header is reset at once.
  StartRecvNakedDataListen ignored the address tried and listened on the PC's LAN address,
  so the probe stopped there. Both not done, with these blockers.

## T1 test and picture upload (`tools/rest_functions_sdk_capture.py` sections `t1_test`, `pic_upload`)

- StartT1Test(user): 0x118000 with no tail; a status-1 reply opens a session on the kept-open
  connection (the earlier "fails on a positive ACK" came from a fake device that closed it).
  GetT1TestStatus is 2 while it runs and 3 after a BE32 size word below 5 or a closed
  connection; frames with a size of 5 or more are consumed. SendT1TestData returns TRUE and
  sends nothing (length 0: 17); StopTT1Test closes, TRUE once then 12. Native
  `camera_native_t1.T1Test` (behind `_allow_control`), compared in `test_native_t1.py`.
- PicUpload(user, file, parameter): only a parameter whose LE32 size word is 80 is accepted.
  0x11131a carries an 80-byte tail (copies, two swapped WORDs, a reversed DWORD, the file
  size BE32 at 16); after a status-1 reply the SDK sends BE32 (size + 4) and the file. State /
  progress: 2 / 0 while waiting, 1 / 100 after a status-0 or status-1 answer, 4 / 0 after a
  closed connection. NET_DVR_UploadClose answered 12 for these handles. Native
  `camera_native_upload.PicUpload` (behind `_allow_write`), compared in `test_native_upload.py`.
- StartRecvNakedDataListen reads its port as LE16 at offset 0 of the parameter but listened
  on the LAN address whatever text was at offsets 0 and 2: stopped to stay on loopback.

## Pictures, database progress, calibration and link address (round 5, 2026-11-28)

Sections `picture_file`, `picture_model`, `db_progress`, `vcalib_upgrade` and `link_addr` of
`tools/rest_functions_sdk_capture.py`; compared in `test_native_devfam_replies.py`.

- GetPicture(user, device file, local file): the GetPicture_V30 request; on a positive
  reply the SDK creates or truncates the local file and writes the body verbatim (an empty
  ACK gives an empty file). Status 13 / 0 / 2 / closed -> 23 / 9 / 2 / 9 and an existing file
  is left alone; a missing local folder gives 34 after the request; no local name, 17 before
  it. Native `camera_native_devfam_misc.get_picture_to_file`.
- GetPictureModel: reply body = BE32 first length, BE32 second length, 20 bytes not copied,
  then the two data blocks; the SDK writes the lengths at output 0 and 4 and copies the
  blocks into the caller buffers whose pointers are at output 32 and 40. Found by giving the
  output structure caller buffers at every pointer slot. A body shorter than its lengths is
  zero-completed by the SDK and huge lengths crashed it: the native
  `camera_native_devfam_vca.picture_model` refuses such bodies.
- Inquire/Search Face/Snap DB progress: after the open's ACK the connection stays open; a
  kind-2 block sets the progress to its BE32 word (unclamped), kind 1 sets 100 for good, a
  close before kind 1 gives 400, other kinds are ignored; the call sends nothing.
  StopSearchDB resets that connection, TRUE then 12 (the old "always 12" came from handles
  whose connection the fake device had already dropped). Native
  `camera_native_devfam_face.DbSearch`.
- VcalibUpgrade(user, channel, file): 0x111163 (reply ignored), then 0x30b02 + BE32 channel,
  then BE32 (size + 4) and the file; the device's result block kind 1 -> state 1 / 100, other
  kinds -> 3 / 0, closed -> 4 / 0. Missing file 35, empty 39. Native
  `camera_native_devfam_vca.VcalibUpgrade` (behind `_allow_destructive`).
- GetLinkAddr(handle, kind, output): with the fake device on 127.0.0.2, kind 1 on a preview
  handle and kind 2 on a playback handle write the LOCAL address of the link
  (`127.0.0.1` + NUL); other kinds 12 / 17. Kind 3 corrupted the SDK heap. Native
  `camera_native_preview_ext.link_address` (the transport socket's own address).
- Still open, with the measured reason in `docs/coverage/devfam_functions.json`:
  GetFaceMatchPic and GetBlockListPicture write the same few output bytes whatever the
  reply (320 body shapes, caller buffers at every pointer slot); AlgoDebugStart gives 41 on
  an ACK and 43 on any body; VerifyCalibration sends the low 32 bits of the caller's input
  pointer instead of its data, and an 8-byte reply made the SDK write to an arbitrary
  address. (Round 11: both explained by the seven-argument prototype, see below.)

## Read-only physical procedure (not run)

If a face- or VCA-capable device ever becomes available, and only with the owner's
go-ahead: log in natively, call the read functions only (`vca.version`,
`vca.scene_mode`, `vca.work_state`, `face.search(..., 'NET_DVR_FindDataBase')`), and
compare each result with the original SDK's on the same device, one device at a time.
Never call a write or destructive function as part of that check.

## SetPositionRule serializer (round 9, 2026-11-30)

Field-by-field scans from an all-zero structure (`tools/rest_functions_sdk_capture.py`
section `position_rule`, compared in `test_native_devfam_replies.PositionRule`). There is no
rule-type union: the "converted bytes" of the first capture were random floats outside the
valid range. `camera_native_devfam_vca.position_rule_wire` rebuilds the 0x100066 request from the
3236-byte structure (108-byte head, 8 rules of 392 bytes -> 216 on the wire): copies, two
rectangles of four floats as BE16 thousandths (the SDK rule below; the first rectangle with a
negative or too large w / h is sent as zeros with every rectangle after it), the 160-byte area
grid as 20 bytes (the SmartSearch_V40 grid rule). Identical to the SDK on all 14 structures,
the 0.0045 / 0.0235 near ties included, once the thousandths rule was identified on
DetectImage (round 9): `w = WORD(int(f32(x * 1000)))`; when `w <= 6553` the digit
`WORD(int(f32(x * 10000))) - 10 * w` (in int) adds one when it is 5 or more; larger WORDs stay
truncated (0.0025 -> 3, 0.0045 -> 4, 12.3456 -> 12345, -0.0004 -> 1, NaN and overflows -> 0;
288 values on the bench, `camera_native_devfam_vca._milli`). `set_position_rule` sends it
behind `_allow_write`. GetPositionRule (section `position_rule_get`) reads the same wire form back:
`get_position_rule` / `position_rule_view` match the SDK byte for byte on 17 bodies (coordinates as
the nearest float32 of WORD / 1000, grid bits as 0 / 1 bytes, 28 untouched runs listed). The _V41
forms use the same wire with the 5172-byte V41 structure (rules 620 bytes apart, the copied 56 bytes
in seven 8-byte pieces): `form='v41'` of the same functions; both are compared byte for byte.

## DetectImage and DetectImage_V50 (round 9, 2026-11-30)

Section `detect_image` of `tools/rest_functions_sdk_capture.py`, compared in
`test_native_devfam_replies.DetectImage`. What looked like a pointer at 160 is the picture
length; the picture pointer is at 184 (a nonzero length with a NULL pointer crashes the SDK).
`camera_native_devfam_face.detect_image_wire` rebuilds the 0x115003 request from the 216-byte
structure and the picture: a 144-byte tail (BE32 144, WORDs at 4 and 28, two rectangles with the
PositionRule check, the DWORD at 64, twenty unchecked floats as thousandths, the DWORDs at 152,
156 and 160 as BE32) followed by the picture; V50 sends the same bytes. dwSize other than 216 ->
error 17 with nothing sent. The reply body starts with BE32 1112 (else error 6), holds 30
records of 36 bytes and is followed by the records' pictures back to back; status 0 / 2 / 13 /
23 -> errors 9 / 2 / 23 / 49. `detect_image_result` writes the result as the SDK does:
DetectImage 1712 bytes (records of 56, picture pointer at +48), DetectImage_V50 2672 bytes
(records of 88 with four more floats and 4 copied bytes, pointer at +80); the bytes the SDK
does not write keep the caller's content. The SDK reads past a body shorter than 1112 bytes or
than its pictures; natively that is refused. `detect_image` sends one request (read only) and
returns the result and the pictures.

## FindNextSmartPicture (round 9, 2026-11-30)

Section `smart_picture` of `tools/rest_functions_sdk_capture.py`, compared in
`test_native_devfam_replies.SmartPicture`. The result records are 368 bytes (the "184-byte
entries" of the first capture were half records), every complete record of every block 27 is
one result, and the earlier "nothing written" came from a probe that closed the search handle
before FindNext. Each result is copies and swaps plus a union selected by the BE WORD at record
offset 76 (0 full form, 1-2, 3-20 with 19 slightly longer, 21-24 empty); coordinates are BE16
thousandths written as float32. `camera_native_devfam_vca.smart_search_picture` returns the
results and the final state (1003, or 1001 when no block had a nonzero count). FindNextSnapPic
was hit by the same early-close probe; it is mapped below.

## FindNextSnapPic (round 9, 2026-11-30)

Section `snap_picture` of `tools/rest_functions_sdk_capture.py`, compared in
`test_native_devfam_replies.SnapPicture`. After the FindSnapPicture or AdvanceFindSnapPicture
open, block 27 carries a BE32 count and 6196-byte records (the "3100-byte entries" of the first
capture were half records); blocks add up and a partial record is ignored, as for
FindNextSmartPicture. Each result writes the nine BE32 words at 0..35 as little-endian DWORDs
(picture ID, picture length, time, similarity) and copies min(length, 6144) bytes of the picture
buffer at 52, the length being the word at 4 (written unclamped). Bytes 36..51 and the rest of
the buffer keep what the caller had: `snap_picture_view(record, caller)` takes that structure
(zeroed by default). `camera_native_devfam_face.snap_picture_search` returns the results and the
final state.

## GetSmsListInfo (round 10, 2026-11-30)

Section `sms_list` of `tools/rest_functions_sdk_capture.py`, compared in
`test_native_devfam_replies.SmsList`. The earlier 17 (private login) and 189 (ISAPI login)
came from the argument shape, not from a capability: the call is (user, start time, end time,
list structure) and the SDK sends it as soon as the structure holds a buffer pointer at +16.
Request 0x111307 with a 16-byte tail (each time's first 8 bytes, the year WORD swapped to big
endian). The reply body carries the SMS count as BE32 at 4 and 20-byte records from 16; the SDK
writes 32 and the count at 0 / 4 of the structure, returns FALSE (error 0) when the buffer size
at +24 is not larger than 20 x count, else copies each record (BE32 -> DWORD, 8 bytes, swapped
WORD, 6 bytes). `camera_native_devfam_misc.get_sms_list` sends it once and returns the
structure head, the SDK's return value and the records; a body holding fewer records than its
count, which the SDK reads past, is refused.

A 0xFF scan of every byte of the second login reply (CapabilityLogin) left the 17 of
SetDialParam, FindFaceMatchAlarm, GetAddrInfoByServer and GetPicture_V50 unchanged: for them the
17 is not a capability check either.

## FindMatchPicture, GetFaceMatchPic, GetBlockListPicture (round 10, 2026-11-30)

Section `face_pictures` of `tools/rest_functions_sdk_capture.py`, compared in
`test_native_devfam_replies.FacePictures`. The replies were never parsed before because the
zero bodies tried did not carry the right size word: each reply is an ACK body of a fixed size
whose first BE32 is that size (84 / 32 / 308 bytes), followed by the pictures back to back. The
SDK writes a result structure (96 / 48 / 512 bytes; DWORDs and picture lengths, see
`camera_native_devfam_face.PICTURE_RESULT_FORMS`) and copies each picture into the caller's
buffer whose pointer is in the result. With another size word FindMatchPicture fails with
error 6 while GetFaceMatchPic and GetBlockListPicture return TRUE with an empty result.
`picture_read` sends the request (the form learned earlier) and returns the result and the
pictures; a body shorter than its size or its pictures, which the SDK reads past, is refused.

## SetDialParam (round 10, 2026-11-30)

Section `dial_param_set`, compared in `test_native_devfam_replies.DialParamSet`. The earlier 17
was the size check: NET_DVR_DIALPARAM must carry dwSize 532 (the size GetDialParam writes). The
request 0x111303 is the GetDialParam request form followed by the 292-byte GetDialParam reply
rebuilt from the structure, the address texts turned back into binary (IPv4 as `%d.%d.%d.%d`,
IPv6 as `inet_pton`, invalid text as zeros). `camera_native_devfam_misc.set_dial_param` sends it
behind `_allow_write`; address texts that are not empty or well formed are refused instead of
reproducing the SDK's lenient parsing.

## GetPicture_V50 (round 10, 2026-11-30)

Section `picture_v50`, compared in `test_native_devfam_replies.PictureV50`. NET_DVR_PIC_PARAM is
a pointer structure (file name at 0, picture buffer at 8, its size at 16, optional length pointer
at 24); with them set the SDK sends GetPicture_V30's 0x111149 request and copies the picture.
`camera_native_devfam_misc.get_picture_v50` returns the picture and its length or the SDK's
error (empty body or a picture over the buffer -> 43).

## GetAddrInfoByServer (round 11, 2026-11-30)

Section `addr_info`, compared in `test_native_devfam_replies.AddrInfo` (342 cases). The earlier
17 came from the lengths: the input is 512 bytes and the output exactly 1152 (type 0), 512
(types 1, 2, 3, 6, 7) or 1024 (types 4, 5). Because this function makes the SDK open its own
connections to a server named in the input, the capture runs with
`tools/loopback_netguard.py`: the Windows socket and name-lookup exports of the capture
process are hooked so that only 127.0.0.1 is reachable (ports 80 and 8000 redirected to the
bench server) and host names are answered as 127.0.0.1 without DNS. With zero inputs types 6
and 7 tried 0.0.0.0; nothing left the machine.

- Types 0..5: HTTP POST to port 80 with an XML body: queryRegisterServer (country), queryServerInfo
  (server type), queryDeviceInfoByNickName / BySerial and checkDeviceInfo. Types 6, 7: the
  resolve-server binary request (nickname cut to 32 bytes, or serial) to the port in the input;
  no HTTP fallback.
- The reply is searched as text, not parsed as XML: `<ret>`, `ddnsdomain` / `alarmdomain`
  (type 0), `ip` / `port` (type 1), `ip` / `httpport` (types 2, 3), plus the status from `ret`
  and `region` (types 4, 5). `</tag>` before `<tag>` made the SDK crash; the native side
  refuses that reply.
- `camera_native_devfam_misc.get_addr_info_by_server` sends one request and returns the fields;
  `addr_query_output` rebuilds the output buffer exactly as the SDK leaves it.
- Deliberate differences: lenient server forms, unescaped quotes or angle brackets and fields
  that run into the next one are refused before sending; replies with an over-long text, a body
  past 2048 bytes (SDK: TRUE with error 11 on a cut body) or reversed tags are refused.
- Not verified against a real DDNS / IP server (no network contact allowed). No element filling
  the command port of types 2..5 was found among about 4000 names.

## Thousandths rule: 64-bit conversion (round 11, 2026-11-30)

`camera_native_devfam_vca._milli` converted the float products to integers through 32 bits; the
SDK goes through 64 bits (found by the maintenance session on SET_CALIBRATION, 78 values). From
|x| * 1000 >= 2^31 the old rule gave 0 where the SDK keeps the low WORD (61466844.0 -> 0xA000), and
the rounding digit was wrong where |x| * 10000 passed 2^31 (238616.64 -> 0x41, not 0x40). Fixed;
the `position_rule` (`large_xy`) and `detect_image` (`large_floats`, `large_floats_2`,
`large_rects`) sections now carry 24 edge values, six of which the old rule got wrong.

## FindBackgroundPic (round 11, 2026-11-30)

Section `background_pic`, compared in `test_native_devfam_replies.BackgroundPic`. The prototype is
(user, channel, picture buffer, pointer to a DWORD length): the SDK never gets the buffer size,
which explains the heap corruption of the first probe. The reply body is a BE32 picture length
followed by the picture; `camera_native_devfam_vca.find_background_pic` returns the picture.
A declared length beyond the body (the SDK reads past it) and 1..3 byte bodies (the SDK crashed)
are refused natively.

## FindFaceMatchAlarm, FindNextFaceMatchAlarm, FindFaceMatchAlarmClose (round 11, 2026-11-30)

Section `face_match_alarm`, compared in `test_native_devfam_replies.FaceMatchAlarm`. Every earlier
attempt gave 17 because the structure holds two NET_DVR_TIME values (start at 4, end at 28) that
the SDK validates: a zeroed structure has month and day 0. The shape came from random sampling of
the structure (one accepted trial out of 180000) and field-by-field minimisation. The results are
328-byte records in blocks 27, each converted into a 488-byte result.
`camera_native_devfam_face.face_match_alarm_search` sends the request and returns every result
exactly as the SDK writes it, with the final FindNext state. The IPv6 text follows the BSD
inet_ntop form the SDK uses, not the Windows one (no ISATAP or translated forms).

## VerifyCalibration (round 11, 2026-11-30)

Section `verify_calibration`, compared in `test_native_devfam_replies.VerifyCalibration`. The real
prototype has seven arguments (user, command, channel, input, input size, output, output size).
The "low bits of the input pointer" of the first bench were the channel, and the arbitrary write
came from the output arguments that were not passed. The input floats travel as thousandths
(the `_milli` rule, plus one BE32 value rounded half up); the reply carries thousandths that the
SDK writes back as floats. `camera_native_devfam_vca.verify_calibration` returns those floats.

## Raw data listener and round 12 attempts (2026-11-30)

Section `naked_data`, compared in `test_native_devfam_replies.NakedData`. The earlier probe had
stopped because the SDK opens its raw-data listener on the PC's LAN address; the capture now runs
with `tools/loopback_netguard.py`, which also forces every bind to 127.0.0.1. One message per TCP
connection (LE32 size word, then the data), delivered to the callback for type 1 only.
`camera_native_devfam_misc.NakedDataListener` reproduces the framing on an address the caller
names (127.0.0.1 by default).

Random sampling found the shape of the active-registration server (StartServer): LE32-sized
messages, a BB BF signature and command byte 1 reach the register callback and get a 52-byte
answer. The session meaning was not mapped, so these remain not done. GetBMPByTime (800000
argument shapes), AlgoDebugStart (600 replies, 2800 login patches) and CreateOpenEzvizUser (800
JSON replies) produced nothing new; the attempts are in the coverage blockers.

## StartServer / StopServer (round 13, 2026-11-30)

Section `register_server`, compared in `test_native_devfam_replies.RegisterServer`. A fake device
connects to the StartServer listener (loopback, network guard). One LE32-sized message per
connection, read within 1 s. Accepted messages (size 32..1 MiB, minimum versions in bytes 4 and 5,
command 00 01 00 00 at 8, a length at 187 that fits) get a 60-byte answer and a register-callback
call, then a reset; that reset can discard the answer on the client, which explains the earlier
unexplained resets. The alternating byte is the registration ID the SDK assigns.
`camera_native_devfam_misc.RegisterServer` reproduces acceptance and answer on an address the
caller names. SetRegisterCallBack stays not done: the structure it hands over contains one
16-byte block transformed from the message (likely a cipher) that was not reproduced.

## Round 14 levers on the open entries (2026-12-01)

The login variants of the get/set tools (pattern bodies, their byte overrides and every single
bit flipped over the pattern bodies) left AlgoDebugStart at 41 and GetBMPByTime at 23. The one
"error 0" under byte 73 bit 7 needs a refused login just before it in the same process, so it
is a state artifact. Structures with an exact dwSize, with or without a 76-byte condition,
also left GetBMPByTime at 23. CreateEzvizUser now connects (port WORD at 130) but returns 5002
at once without sending anything. The other entries (EZVIZ deletes, AlgoDebugSend / Stop,
SetRegisterCallBack) have no login or size field these levers act on.
