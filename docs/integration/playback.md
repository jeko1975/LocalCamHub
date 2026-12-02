# Playback family: file search, download, playback, locks (native)

Private native stand-ins for the HCNetSDK V6.1.9.4 playback family. Nothing here is
wired into production: the production microSD path (`camera_native.Session.files` /
`download`, `camera_native_download_name*`, `native_recordings`, `sd_recordings*`) is
unchanged and only its measured wire forms are reused, read-only.

- `camera_native_playback.py`: pure serializers, reply parsers, control mapping,
  write guards. No I/O.
- `camera_native_playback_session.py`: transports over an authenticated
  `camera_native.Session` (`FileFinder`, `Transfer`, guarded writes).
- `tools/playback_sdk_capture.py`: capture/compare against the original SDK on the
  loopback bench (`tools/sdk_oracle.py`). Not part of the runtime package.
- `test_playback_sdk_fixtures.json`: what the SDK sent on 2026-11-27 for synthetic
  inputs and how it decoded synthetic replies (no camera, no real data).
- Tests: `test_native_playback.py` (pure), `test_native_playback_session.py`
  (loopback TCP fake peer), `test_native_playback_sdk_fixtures.py` (fixture
  comparison and coverage file check). None loads the SDK.
- Coverage: `docs/coverage/playback.json`.

## How the SDK comparison was done

`python tools/playback_sdk_capture.py capture --sdk-dir <SDK folder>` logs the
original SDK in to a fake device on 127.0.0.1 (synthetic login), calls the playback
APIs with synthetic arguments and records each request. `compare` (and the unit test)
rebuild the same requests with the native serializers. Compared: tail bytes, size,
command word, and the SDK's success/failure and decoded output for the synthetic
replies. Not compared: header bytes 8:12 (auth word) and 24:30 (client MAC), which
are bench-specific (the SDK's login form differs from the native one accepted by the
real cameras). Result of the committed fixture: 44 cases, 0 mismatches.

## Wire forms (all requests in control family 0x63000000)

| SDK API | Wire | Tail |
| --- | --- | --- |
| FindFile_V30 / _V40 | 0x111040 | 148 bytes: channel, file type, lock state, use-card word, card (first 20 bytes), start, end (6 BE DWORDs each), then 64 bytes of V40 extension: quick-search at tail offset 86, stream type at 116 |
| FindFile (legacy) | 0x30100 | 80 bytes: channel, file type, 24 zero bytes, start, end. Reply entries are 44 bytes (see the second part below) |
| GetFileByTime / _V40 | 0x30102 | 64 bytes: channel, start, end, flags `00 01 00 00`, 8 bytes; byte 60 = stream type |
| PlayBackByTime / _V40 | 0x30102 | same with flags `00 00 00 00` (the download flag is cleared) |
| GetFileByName, PlayBackByName | 0x30101 | exact file name, no NUL |
| PlayBackControl START | 0x30103 | BE offset; only 0 captured and accepted |
| PAUSE / RESTART | 0x30107 / 0x30108 | 4 zero bytes |
| SETPOS (by name) | 0x30107, 0x30105 + BE percent, 0x30108 | |
| SETTIME (by time) | 0x30107, 0x30120 + NET_DVR_TIME, 0x30108 | |
| SETSPEED | 0x30122 | BE kbps |
| keepalive | 0x30109 | 4 zero bytes; native every 2 s (production timing), the SDK sent one per 4.5 s of playback on the bench and none during a 3.5 s download gap |
| LockFileByName / UnlockFileByName | 0x30112 / 0x30113 | 548 bytes: name in a 32-byte NUL-terminated field, zero padding |
| UpdateRecordIndex | 0x116108 | BE channel |

Replies:

- Search ACK: family 1, status 1, no body. The SDK accepts size word 16 and fails
  with error 43 on size word 0; the production path reads size 0 from real cameras.
  The native parser accepts both. Then blocks 25 (begin), 27 (count + 80-byte
  entries), 26 (end).
- Entry (80 bytes): name[32], start, end, size (BE DWORD, Unix-like local wall
  clock), card[32] (44..76), lock byte (76), unmapped byte (77), quick-search (78),
  stream type (79). The SDK reports byFileType 132 for every synthetic entry (0 when
  quick-search is set): its source is not mapped and no file type is returned.
- OPEN: (16, 0x29000000, 1, 0) positive; (44, 0x3a000000, 18, 0) + 24 zero + BE 40
  busy (SDK error 5, native `DeviceBusy`, never retried). Anything else:
  `UnmeasuredReply`.
- Media: block 19 (16-byte prefix + IMKH header), 20 (data), 21 (empty end). The SDK
  wrote exactly header + media to its file, as the native transfer does.
- Lock/unlock/index ACK: (16, 1, 1, 0) positive (SDK TRUE); header status 0 or 2 made
  the SDK return FALSE (errors 9 and 2): native `WriteRejected` with the raw status,
  no error-code mapping. Anything else: `UnmeasuredReply`.
- STOP (StopGetFile, StopPlayBack) and FindClose_V30 send no packet: the connection
  is closed.

## Usage

```python
import camera_native_playback as wire
import camera_native_playback_session as playback

files = playback.search(session, channel, start, end)            # naive camera wall-clock times
playback.get_file_by_name(session, files[0]['name'], target_path)  # new file only

handle = playback.play_back_by_time(session, channel, start, end, on_data=callback)
handle.control(wire.PLAYSTART)
threading.Thread(target=handle.run).start()     # 'complete' or 'stopped'
handle.control(wire.PLAYPAUSE); handle.control(wire.PLAYRESTART)
handle.save(path); handle.stop_save(); handle.stop()

playback.lock_file_by_name(session, name, _allow_write=True)      # write-class
```

`_allow_write` must be exactly `True` and is checked before any argument; locks,
unlocks and index updates were never sent to a real camera.

## Divergences from the SDK (deliberate)

- Card numbers over 20 bytes and lock names over 31 bytes are refused (the SDK
  silently truncates them and would act on a different value).
- FAST, SLOW, NORMAL, START/STOPAUDIO and GETTOTALLEN raise `RendererOnly`: the SDK
  sent no request for them (local renderer); the native session has no renderer.
- GETPOS/GetDownloadPos/GetPlayBackPos: the SDK sends nothing; native returns 100 at
  completion, otherwise a percent of the catalog size hint, `None` without a hint.
- PlayBackSaveData always writes the system header first and never overwrites.
- The SDK's zero-length data callback of type 16 is not reproduced.

## Second part (2026-11-27): searches, locks, labels, reverse and V50 playback

- `camera_native_playback_ext.py`: pure serializers/parsers of the forms below. No I/O.
- `camera_native_playback_session.py`: `ResultFinder`, `find_events`, `find_pictures`,
  `find_labels`, `find_files_legacy`, `find_file_by_card`, `smart_search`,
  `inquiry_record_time_span`, `play_back_by_time_v50`, `play_back_by_name_v50`,
  `play_back_reverse_by_name`, `play_back_reverse_by_time`, and the guarded writes
  `lock_file_by_time`, `unlock_file_by_time`, `lock_stream_file_by_time`,
  `unlock_stream_file_by_time`, `lock_file_by_name_v40`, `delete_record_label`,
  `modify_record_label`. `search(...)` also takes the FindFile_V50 fields.
- `tools/playback_ext_sdk_capture.py` -> `test_playback_ext_sdk_fixtures.json` (40 cases,
  0 mismatches), checked by `test_native_playback_ext.py`.

Method (black-box only, no DLL code or data read): structures laid out from the public
structure pages on open.hikvision.com; the accepted shape found by scanning sizes until
the SDK stopped answering error 17 (e.g. NET_DVR_TIME_LOCK 76 with NET_DVR_LOCK_RETURN
72, NET_DVR_STREAM_TIME_LOCK 144); each input byte perturbed once to see where it lands
in the request; reply entry sizes found by scanning block-27 entry sizes until
FindNext* returned 1000; each reply byte perturbed once to see where the SDK writes it.
The fixture then records patterned inputs and synthetic replies, and the native code is
compared on tails, sizes, command words and decoded fields.

| SDK API | Wire | Tail / reply |
| --- | --- | --- |
| FindFile_V50 | 0x111040 | V40 form; extension: 84 draw frame, 85 find type, 86 quick, 87 special type (0 only), 88..92 BE volume, 92..108 GUID, 116 stream, 117 audio flag. Replies: 80-byte entries -> NET_DVR_FINDDATA_V50 |
| FindFileByEvent, _V40, _V50 | 0x90413 | 336 bytes: BE16 major, minor; start/end DWORDs = wall clock minus the client UTC offset; BE16 signed offset in minutes at 12 (-60 on the bench: PC standard time, no DST); lock type at 14; motion channels (major 0, 1..64) or alarm inputs (major 1, 1..128) as LSB-first bitmask at 80. Replies: 256-byte entries (times decoded as UTC, 32-byte channel bitmask) |
| FindPicture | 0x111148 | 140 bytes (NET_DVR_FIND_PICTURE_PARAM; byte 11 constant 1). Replies: 144-byte entries |
| FindRecordLabel | 0x111158 | 136 bytes. Replies: 148-byte entries (name[40], time, identifier[64]) |
| DelRecordLabel / ModifyRecordLabel | 0x111157 / 0x111165 | 1608 / 176 bytes (write-class) |
| FindFile (legacy), FindFileByCard (type 0) | 0x30100 | 80 bytes; replies: 44-byte entries (name[32], start, end, size). FindFileByCard does not send the card; type 1 is refused locally (error 17) |
| SmartSearch | 0x1110c1 | 832 bytes: channel, condition type 0, BE16 word, times, 64x96 motion grid LSB first. Replies: 112-byte entries (two times as BE DWORDs) |
| InquiryRecordTimeSpan | 0x116107 | channel, 68, record type, 63 zero. Reply: 88-byte body with BE32 size word (an empty ACK -> SDK error 6) |
| Lock/UnlockFileByTime | 0x30114 / 0x30115 | 76 bytes NET_DVR_TIME_LOCK (write-class) |
| Lock/UnlockStreamFileByTime | 0x30118 / 0x30119 | 144 bytes NET_DVR_STREAM_TIME_LOCK (write-class) |
| LockFileByNameV40 | 0x30112 / 0x30113 | the LockFileByName/UnlockFileByName forms (write-class) |
| PlayBackByName_V50 | 0x30101 | exact name, as PlayBackByName |
| PlayBackByTime_V50 | 0x30102 | PLAYCOND form; 52 draw frame, 54/55 volume type/number, 56..60 BE file index, 60 stream, 61 audio, 62 course |
| PlayBackReverseByName, _V50 | 0x30123 | exact name; PLAYSTART sends the forward START 0x30103 and the SDK takes the forward 19/20/21 media blocks |
| PlayBackReverseByTime_V40 | 0x30124 | PLAYCOND form, download flag clear |

Lock and label writes use the ACK classification of LockFileByName: positive
(16, 1, 1, 0); status 0 made the SDK return FALSE with error 9 (native `WriteRejected`).
The event-search UTC offset is an explicit argument: the SDK took it from the PC clock
and how a camera uses it is not verified (see the physical check below).

## Playback GET/SET identifiers (`camera_native_playback_config.py`)

`tools/playback_config_sdk_capture.py` runs the survey of
`tools/maintenance_sdk_capture.py` on the playback-family identifiers (one child process
each, loopback only); `generate` writes `camera_native_playback_layouts.py` from the
verified rows only (`test_playback_config_sdk_fixtures.json`, `test_native_playback_config.py`).
Verified: GET/SET RECORDCFG (108/109), JPEGCFG_V30, JPEG_CAPTURE_CFG, PICTURE_INFO,
CAPTUREPIC_CFG, PIC_MODEL_CFG, RECORD_PACK, CLOUD_STORAGE_CFG (reads need
`_allow_secret_bytes=True`), GET DEV_STORAGE_CFG and GET RECORDING_END_TIME (8-byte
body). BE16-size-word structures needed the reply sizes of `camera_native_config_table`
(the bisection assumes a BE32 word). `read` returns the SDK structure bytes; `write`
takes SDK structure bytes, checks `_allow_write=True` first and sends once.

## Third part (2026-11-27): remaining functions (`camera_native_playback_rest.py`)

Measured on the same loopback bench (`tools/fn_preview_alarm_sdk_capture.py`,
`tools/devfam_functions_sdk_capture.py`, `tools/rest_functions_sdk_capture.py`):

- PlayBackByTime_NEW(user, channel, start, stop, a, b): 0x3010c, 60-byte tail (channel,
  start and stop as six BE32 words, a, b). The bytes earlier taken for SDK-internal data
  are the 5th and 6th arguments. `play_back_by_time_new`.
- ClosePlayBack(user, value): 0x111430 + value BE32 on a short connection; 0/2/23/body/
  closed -> 9/2/49/43/9. `close_play_back` behind `_allow_control=True`.
- InsertRecordLabel: the 16-byte token is a fresh random GUID v4 per call (Windows byte
  order); `insert_label_tails` is byte-identical for the same token. The replies on the
  media connection are not measured: no sender (still refused with `UnmeasuredWire`).
- Backup, BackupByName/ByTime/Picture and Backup types 1..5 (0x1110e0/e1/e2, 0x30d2c,
  0x116118): requests compared byte for byte (`camera_native_devfam` layouts); the SDK
  keeps the connection open after the ACK. GetBackupProgress = the BE32 value of each
  8-byte-headed frame pushed on it (after 100 later frames are ignored; a broken frame or
  a closed connection gives 400); StopBackup sends nothing, closes it, TRUE once then 12.
  `BackupJob` behind `_allow_write=True`.
- PlaybackRequest(user, request): byte 0 selects 0x30101 (152-byte tail) or 0x30102 (104
  bytes); compared, the 4-byte client tick count (GetTickCount, BE32) written natively.
  After the ACK the SDK returns TRUE, resets the connection and delivers no media (no
  framing to decode); the request token (that tick, little endian) is written into the
  caller's structure at offset 252. `playback_request` sends it once, behind
  `_allow_control=True`, and returns the token.
  SetPlaybackResponseCallBack: TRUE for any arguments, never called back
  (`PlaybackResponseCallbacks`).
- SmartSearch_V40(user, condition): 0x1110c1, the wire of the legacy SmartSearch. The
  condition is read up to byte 6239; the byte at 76 (search condition type) selects a
  union: type 0 = the 64x96 byte grid at 96..6239 sent as 768 bytes (output byte j = OR
  of grid byte 8j+i shifted left by i, so 0/1 grids give the LSB-first bitmap) plus the
  byte at 77; types 4..255 leave the union zero; types 1..3 are refused natively (on a
  zeroed union their bytes are plain copies, but 7/73/4 request bytes depend on other
  fields and are not explained by byte copies on random inputs). Start/end time bytes are
  validated (17) as the SDK does. Results: 112-byte SearchNextInfo entries.
- Local-output playback (PlayBackByName/ByTimeLocDisplay, PlayControlLocDisplay,
  StopLocDisplayPlay): see `docs/integration/fn-preview-alarm.md`.

## Not implemented (refused with `UnmeasuredWire`, nothing sent)

- InsertRecordLabel sender (see above).
- GetFileByName_V50: the SDK faulted on every probed shape.
- Client-side only (the SDK sends nothing): SetPlayBackSecretKey, PlaybackGetNPQStat and
  PlaybackSetNPQNotifyParam return measured windowless answers through
  `camera_native_preview_ext.handle_call` (playback handle: 0/0, 0/0 and 0/17; other handles
  error 12; NULL structure 17); there is no decryption or NPQ transport. PlayBackCaptureFile
  and SetPlayBackESCallBack have client-side Python equivalents in
  `camera_native_render_client.py`.
- Event major types other than motion and alarm input; START with a non-zero offset,
  PLAYFRAME and the other uncaptured control codes.
- RECORDCFG_V40 (value-dependent byte map), the STD/ISAPI recording-host identifiers
  (classified not applicable) and the identifiers whose GetDVRConfig/GetDeviceConfig
  sends nothing (see docs/coverage/playback.json).

## Physical read-only check procedure (prepared, NOT run)

Only after the owner's go-ahead, on one camera with a microSD card, outside the write
test. Reads only: never call a lock, label, backup or SET function.

1. `playback.search(session, 1, start, end)` for one hour with recordings, then the same
   with V50 fields (`find_type=0`, same wire): both must list the names of the
   production `Session.files`.
2. `playback.find_files_legacy(session, 1, start, end)`: names/times as in step 1.
3. `playback.find_events(session, 0, start, end, utc_offset_minutes=<offset>, channels=[1])`
   with the camera's offset and with 0: note which one returns the motion recordings of
   step 1 (this fixes the meaning of the offset field).
4. `playback.find_pictures(session, 1, start, end)` and `playback.find_labels(session, 1,
   start, end)`: record the reply (empty is valid; a refusal must surface as SearchRefused).
5. `playback.inquiry_record_time_span(session, 1)`: compare with the first/last file.
6. `playback.play_back_reverse_by_name(session, name)` and `play_back_by_time_v50(...)`:
   START, run 5 s, stop; SYSHEAD then data must arrive.
7. `camera_native_playback_config.read(session, n, 1)` for 108, 1090, 1280, 1783, 3108,
   6196, 6240, 6301, 6312 (6303 only with `_allow_secret_bytes=True`): compare with the
   SDK `NET_DVR_GetDVRConfig` output on the same camera.

Unmeasured replies are recorded as such (the native code fails closed); a refused
request is never retried in a loop.

## Not verified

- No request of this module was sent to a real camera; physical checks need the
  owner's go-ahead and are run by the coordinator.
- Real camera replies to playback controls, locks and index updates; the busy and
  other refusal shapes outside OPEN; behaviour with more than one playback
  (MaxPlayBackNum).
- Timing of the SDK's asynchronous SETPOS/SETTIME sequence (it sends them later);
  the native session sends them immediately.

## Priority-1 round (2026-11-28): label insert, GetFileByName_V50, legacy entry points

Sections `record_label`, `file_by_name_v50`, `realplay_legacy` and `legacy_entry_points` of
`tools/rest_functions_sdk_capture.py`, compared in `test_native_p1_rest.py`; statuses in
`docs/coverage/fn_p1_rest.json` (`python tools/rest_functions_sdk_capture.py coverage`).

- InsertRecordLabel sends 0x111156 and 0x111154 back to back on the playback connection
  and returns TRUE at once whatever the device answers (21 reply cases); it zeroes the
  first 64 bytes of NET_DVR_LABEL_IDENTIFY. Native `camera_native_playback_rest.insert_record_label`
  (behind `_allow_write`) sends the same tails and reads nothing back.
- GetFileByName_V50 takes a structure whose first two fields are pointers (device file
  name, local file); byte 16 nonzero -> 7, the rest ignored. It sends the GetFileByName
  OPEN byte for byte and downloads the same file. Native `get_file_by_name_v50`.
- NET_DVR_RealPlay / RealPlay_V30 (CLIENTINFO, bit 31 = sub stream, confirmed on the wire),
  SetRealDataCallBackEx, SetPlayDataCallBack and the legacy PlayBackControl behave as their
  compared V40 forms on the same loopback streams; SetDVRMessageCallBack_V30 (alarm,
  section `message_callback_v30`) receives what V31 receives for the same pushes.
- SetESCallBack and RealPlaySpecial (2026-12-01, loopback RTSP fake, sections `es_callback`,
  `rtsp_special`, `ps_mux`): `camera_native_preview_ext.RealPlaySpecialSession` rebuilds the
  SDK RTSP session byte for byte; `EsDelivery` gives SetESCallBack the SDK's callbacks and
  `PsMux` gives the RealPlaySpecial data callback the SDK's re-multiplexed PS, both compared
  byte for byte on random streams. On RealPlay_V40 TCP / UDP handles SetESCallBack is still
  never called by the SDK.
- Files (section `file_outputs`): PlayBackSaveData before START writes header + media
  exactly as the native `Transfer.save`; CaptureJPEGPicture writes the same JPEG as the
  native `capture_jpeg_file` for a JPEG reply (the SDK also writes non-JPEG and empty bodies
  and overwrites files, the native side refuses both); status 13 -> 23 in both (also for
  CaptureJPEGPicture_NEW). StopPlayBackSave: TRUE once, then 12, and 12 without a save, as
  the native `stop_save` (`SaveNotActive`). SaveRealData / _V30 returned FALSE with and
  without a hidden window, leaving empty files: not comparable.
- Every other implemented priority-1 entry of preview, playback, alarm and audio carries in
  `fn_p1_rest.json` the measured reason it is not SDK-compared (`Not SDK-compared: ...`).
