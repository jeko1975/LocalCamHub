# microSD search and download: pyEzvizApi PR #420/#422 compared with LocalCamHub

Topic of the pyEzvizApi-ideas work of 2026-11-27 (priority 2). Nothing here is wired into
production: the candidate is `camera_native_sd_improvements.py`; production changes are
proposed as exact diffs below and decided by the coordinator.

- Candidate: `camera_native_sd_improvements.py` (pure receivers, transfer report, MPEG-PS
  inspection, logout after cancellation, identity helpers, SDK fixture comparison).
- Bench: `tools/sd_improvements_sdk_capture.py` -> `test_sd_improvements_sdk_fixtures.json`
  (original SDK V6.1.9.4, loopback scripted peers only, 34 cases, 0 mismatches).
- Tests: `test_native_sd_improvements.py` (31, loopback fakes and the fixture; no camera,
  no DLL).
- Physical procedure (owner/coordinator only): `tools/sd_pyezvizapi_check.py`, below.
- Coverage: `docs/coverage/pyezvizapi_sd.json`.

## Sources (read as text, pinned)

| What | pyEzvizApi file @ commit |
| --- | --- |
| PR #420 LAN SD download (H9c) | `pyezvizapi/streaming/local/playback.py` @ e4af41eccbeee9ceb6a39aa9f804b21a5394de31 |
| PS framing / PTS span | `pyezvizapi/streaming/media/mpegps.py` @ e4af41ec |
| PR #422 LAN SD search | `pyezvizapi/streaming/local/recordings.py` @ 7e4d81148621b2097cf0798ed961434aac7afa80 |
| PR #423 shared session lifecycle | `pyezvizapi/streaming/local/sd_session.py` @ 57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772 |

No code was copied: the ideas are re-implemented and checked against the original SDK.

## Comparison

| Aspect | pyEzvizApi (#420/#422/#423) | LocalCamHub production | Verdict |
| --- | --- | --- | --- |
| OPEN tail 0x30102 | 13 BE words + `00 01` + 10 zero bytes | identical 64 bytes (test) | same |
| START 0x30103 | 4 zero bytes | same | same |
| Keepalive 0x30109 | none (20 s H9c clip) | every 2 s on the media connection, signed when sent (SessionV2) | ours: EZVIZ firmware stops without it; the SDK sends it too |
| Busy OPEN (0x3a000000, 18, ..40) | numeric refusal, no retry | `temporary_device_refusal`, worker retry (3 attempts, 2/4 s) | ours keeps the existing worker policy; no transport retry in either |
| Header block 19 | 16-byte prefix read as advertised bytes / seconds / frames / header size; header must be exactly 40 bytes, metadata <= 4096 | header size = payload - 16 and IMKH; prefix words discarded | **take**: record the words as diagnostics (the SDK ignores them for progress: bench) |
| Media block 20 | empty block refused | empty block accepted (SDK accepts it too) | keep ours; count empty blocks |
| End block 21 | at least one media block | header + media >= 1024 bytes | equivalent; ours a little stricter |
| Unknown block / control frame in the stream | refused | refused as `invalid_block` (no detail) | **take** the detail: name the end cause and keep the status of a 16-byte control frame (the SDK skips it: bench) |
| Completeness | contiguous MPEG-PS framing to EOF + video PTS span >= request - min(1 s, 5 %), gap <= 1 s | FFmpeg remux + duration >= request - 2 s, optional full decode, sealed publication | ours is stronger end to end; **take** the cheap PS/PTS walk as a diagnostic that tells truncation from a short recording |
| Search 0x111040 | 25/27/26, 80-byte records, records clipped to the range and de-duplicated, 1 MiB / 10000 records | same framing, 4 MiB / 10000 records; clipping and de-duplication in `native_recordings.list_events` | same; ours keeps name and size (by-name path, size hint) |
| Logout | separate connection, status 1 required for success; uses the shared (possibly expired) deadline | own 2 s budget, reply ignored; **skipped when the job was cancelled** (stop event checked before sending) | **take** "logout also after cancellation" and record the status; do **not** fail a validated download on it (the SDK returns TRUE for every logout reply: bench) |
| Identity | login serial must end with the configured serial | none (rows carry no serial) | candidate helper; needs a stored serial first |
| Deadline | one absolute deadline for login, transfer and logout | session deadline + 90 s idle; logout has its own budget | ours (a timeout cannot orphan the session) |
| Staging | spooled temp, fsync, atomic replace | `.sdk.part` -> MP4 -> sealed validation/publication | ours |
| Resume | none byte-level; batch skips already acquired files by hash | archive skips known ids; START offset only 0 measured | no change |

## Bench results (original SDK, loopback only)

`python tools/sd_improvements_sdk_capture.py capture --sdk-dir <SDK folder>`; `compare`.

| Script after START | SDK GetDownloadPos | SDK file | candidate end cause |
| --- | --- | --- | --- |
| header, media, end | 100 | 6184 (header + media) | complete |
| header, end | **100** | **40** | empty_stream |
| header, 100 B media, end | **100** | **140** | short_stream |
| end only | 100 | 0 | end_before_header |
| header (+ media), connection closed | **200**, error 9 | partial | connection_lost |
| header, media, held open 3 s | 0 (any advertised words) | 6184 | (in progress) |
| 16-byte frame (0, 151) inside the media | 100 | 6184 (frame skipped) | control_frame (status 151); `tolerate_control_frames=True` writes the SDK's bytes |
| repeated header / unknown block / end with payload / non-IMKH / size mismatch | 100 | written | refused (deliberately stricter) |

Search: duplicates, reversed and out-of-range records are passed through by the SDK;
a count mismatch and records without block 25 are tolerated; 25+26 gives 1001; a close
before 26 gives 1004 after the records; ACK status 0 makes FindFile_V30 fail (error 9).
Logout: `NET_DVR_Logout` returns TRUE for reply status 1, 0, 2, 151 and a closed
connection.

## The 8 historical `incomplete_transfer` downloads (H8c `plate-b`)

`incomplete_transfer` is the reason of two messages (`sd_recordings.error_reason`):

1. SDK era - `Filmato SD incompleto: la copia verra ritentata.`: `GetDownloadPos` returned
   100 and the raw file had fewer than 1024 bytes. The bench shows that the SDK returns 100
   **only after the camera's end block** and 200 for a dropped connection. So these cases
   were *the camera ending the stream with (almost) no media*: header + end block.
2. Native era (from 2026-10-23) - `La telecamera non ha completato il filmato SD:
   riprovare.`: any refused block sequence, including an end block with less than 1024
   bytes **and any 16-byte control frame inside the media stream**.

Candidate explanations, in order of plausibility, and how to tell them apart:

- **Short chunk at a file edge.** `list_events` cuts files at 5-minute boundaries and
  publishes a tail chunk ending at the file end (`end == native_end`) however short it
  is; `download_raw` extends the requested end by up to 5 s only *inside* the file, so a
  tail chunk gets no extension. Firmware that rounds the requested end down to a keyframe
  (comment in `native_recordings`) returns header + end block when the chunk holds no
  keyframe: exactly case 1. Check: `tools/sd_pyezvizapi_check.py locate` prints
  `duration_s`, `at_file_end`, `to_file_end_s` of each failed id; `clip --edge tail
  --seconds 2` reproduces it on one camera.
- **Keepalive refused on the media connection** (coordinator's review finding). With
  `camera_native.Session` (production 2026-10-23..2026-11-27) every request after login
  carries the same frozen auth word, which the real C6N refuses after about 5 s with
  status 151. If the camera answers a refused 0x30109 with a 16-byte status frame on the
  media connection, production reads it as an unknown block -> case 2. The SDK would have
  skipped that frame (bench). With SessionV2 each keepalive is signed when sent (two
  keepalives -> two different words, loopback test), so this cause should not recur;
  `TransferReport.control_status` (proposed diagnostic `control_status`) would show 151 if
  it does.
- **Recording not yet flushed** for chunks just below `now - 2 min` on a file still being
  written: also header + end block; `locate` shows them as the newest chunk of their scan.

The old failures carried no numeric diagnostics, so none of these is proven for them;
`locate` on the failure days (if the files are still on the card) is the cheapest test.

## Proposed production diffs (not applied)

### 1. Logout also after cancellation, status recorded (`camera_native.py`)

```diff
     def close(self):
         if self.session_id:
             # Logout budget of its own: an expired deadline must not orphan the device session.
             self.deadline=max(self.deadline,time.monotonic()+2)
+            # Nor a cancelled job: Wire.check would refuse the logout before sending it.
+            stop,self.stop=self.stop,None;self.logout_status=None
             try:
-                with self.wire(idle=1) as wire:wire.send(self.command(0x10100));wire.frame()
+                with self.wire(idle=1) as wire:wire.send(self.command(0x10100));self.logout_status=wire.frame()[1]
             except NativeError:pass
-            finally:self.session_id=None;self.key=None;self.password=b''
+            finally:self.stop=stop;self.session_id=None;self.key=None;self.password=b''
```

SessionV2 inherits it (its `close()` calls `super().close()`; LOGOUT never re-logs in).
`logout_status` is a diagnostic (None = no reply); it never fails an operation.

### 2. Name the end cause in the download diagnostic (`camera_native.py` + `sd_recordings.py`)

```diff
-            written=0;header_seen=False;next_keepalive=time.monotonic()+2
+            written=0;header_seen=False;header_bytes=0;next_keepalive=time.monotonic()+2
@@
                         if kind==19 and not header_seen:
                             if len(payload)<20 or struct.unpack_from('!I',payload,12)[0]!=len(payload)-16 or payload[16:20]!=b'IMKH':diagnostic['cause']='invalid_header';raise NativeError('Intestazione video SD non supportata.')
-                            payload=payload[16:];header_seen=True;diagnostic['header_seen']=True
+                            payload=payload[16:];header_seen=True;header_bytes=len(payload);diagnostic['header_seen']=True
                         elif kind==20 and header_seen:pass
                         elif kind==21 and not payload and header_seen and written>=1024:return written
-                        else:diagnostic['cause']='invalid_block';raise NativeNetworkError('La telecamera non ha completato il filmato SD: riprovare.')
+                        else:
+                            diagnostic['cause']='invalid_block'
+                            if kind==21 and not payload and header_seen:diagnostic['end_cause']='empty_stream' if written<=header_bytes else 'short_stream'
+                            elif kind not in (19,20,21) and len(payload)==8:diagnostic['end_cause']='control_frame';diagnostic['control_status']=min(struct.unpack_from('!I',payload)[0],2**16)
+                            else:diagnostic['end_cause']='invalid_block'
+                            raise NativeNetworkError('La telecamera non ha completato il filmato SD: riprovare.')
```

and in `sd_recordings.download_diagnostic` (otherwise the whole diagnostic is dropped):

```diff
-    allowed={'phase','cause','raw_bytes','mp4_bytes','block_count','header_seen','eof_received','attempt'}
+    allowed={'phase','cause','raw_bytes','mp4_bytes','block_count','header_seen','eof_received','attempt','end_cause','control_status'}
@@
     if any(key in value and type(value[key]) is not bool for key in ('header_seen','eof_received')):return None
+    if 'end_cause' in value and value['end_cause'] not in ('empty_stream','short_stream','control_frame','invalid_block'):return None
+    if 'control_status' in value and (type(value['control_status']) is not int or not 0<=value['control_status']<=2**16):return None
     return dict(value)
```

Message, reason (`incomplete_transfer`), retry class and wire stay unchanged; the new keys
appear only on the refused-block path, so existing exact diagnostics are unchanged. The
advertised header words stay in the candidate's `TransferReport` (adding them to every
diagnostic would change the existing exact-diagnostic tests).

### 3. Only after the physical tail check shows `empty_stream` (`native_recordings.py`)

Give a short chunk a keyframe by starting up to 5 s earlier inside the same file (the
symmetric of the existing end extension; the archived clip may overlap the previous
chunk by those seconds):

```diff
         request_end=end
+        request_start=start
+        if 'native_start' in event and (end-start).total_seconds()<10:
+            try:native_start=instant(event['native_start'])
+            except (ValueError,OverflowError,AttributeError):raise RecordingError('Metadati SD non validi: verificare la telecamera.') from None
+            if native_start<start:request_start=start-min(timedelta(seconds=5),start-native_start)
@@
-            return device.download(channel,(start+delta).astimezone(),(request_end+delta).astimezone(),target,int(max_bytes),progress)
+            return device.download(channel,(request_start+delta).astimezone(),(request_end+delta).astimezone(),target,int(max_bytes),progress)
```

### Not proposed now

- PS framing / PTS gate in `sd_recordings._download`: the walker passes synthetic PS and
  H9c output is known to frame cleanly (pyEzvizApi), but H8c/C6N/C90 SD framing is
  unverified; first collect `program_stream` reports with the `clip` step.
- Identity check: needs a stored per-camera serial (rows have none); `login_serial` /
  `identity_matches` are ready.
- Treating `empty_stream` as non-retryable: plausible (an immediate retry asks the same
  empty range), but decided only after `locate`/`clip` evidence.

## Read-only physical procedure (coordinator only, after a go-ahead)

One camera at a time; never `c6n-a`; never `plate-a` 16:55-17:40
(the tool refuses both). Test PC with the source checkout. The tool sends only login,
clock read, file search, download OPEN/START/keepalive and logout; any other command
word is refused before sending.

1. `python tools/sd_pyezvizapi_check.py plan` (offline).
2. `python tools/sd_pyezvizapi_check.py locate --ini <ip_cameras.ini> --camera plate-b
   --log <gateway log with the archive_download_failed lines> --day <each failure day>`
   (search only; `--archive-db` adds manual-replay failures read-only). Record the printed
   profiles (durations and positions only).
3. `python tools/sd_pyezvizapi_check.py clip --ini <ip_cameras.ini> --camera <one camera>
   --day <yesterday> --seconds 10 --work <folder outside the repo>`: one 10 s window from
   the middle of a chunk. Expect `end_cause complete`, `program_stream.complete true`,
   coverage, `logout.state acknowledged`. The clip file is deleted at once.
4. Only if 3 is complete: the same with `--edge tail --seconds 2` (short chunk at a file
   end). `empty_stream` confirms the first explanation and makes diff 3 worth applying.
5. Stop at the first error, an unreachable camera or `guard_refused`. Commit only a summary
   (causes, counts, durations), never names, times or media.

## Draft for docs/SDK_OPEN_SOURCE_RESEARCH.md

- Advertised words in front of IMKH -> pyEzvizApi `streaming/local/playback.py`@e4af41ec
  (`_metadata`, PR #420) -> `StreamHeader`/`TransferReport` -> bench: the SDK progress
  ignores them (3 held scripts).
- Distinct end causes / no publication of an empty stream -> playback.py@e4af41ec
  (`_receive`) -> `StreamReceiver` -> bench: SDK position 100 with 40/140/0-byte files,
  200 on close (20 scripts, 0 mismatches).
- Contiguous PS framing + PTS span -> `streaming/media/mpegps.py`@e4af41ec -> 
  `inspect_program_stream`, `coverage` -> synthetic PS tests (the SDK validates nothing).
- Logout after cancellation with recorded status -> `streaming/local/sd_session.py`@57be4a4f
  (PR #423) -> `close_releasing` + diff 1 -> bench: NET_DVR_Logout TRUE for every reply;
  loopback: production skips the logout once `stop` is set.
- Identity after login -> sd_session.py@57be4a4f -> `login_serial`, `identity_matches` ->
  unit tests only.
- Search framing -> `streaming/local/recordings.py`@7e4d8114 (PR #422) -> `SearchReceiver`,
  `catalog_anomalies` -> bench (9 scripts): SDK passes duplicates/reversed/out-of-range.
- Not taken: acknowledged logout as a success condition, no keepalive, shared deadline for
  logout, exact 40-byte header (available as `strict_header_size`).

## Not verified

Any physical transfer of the candidate; the shape of a real camera's reply to a refused
keepalive; PS framing of H8c/C6N/C90 SD media; the causes of the 8 historical failures
(hypotheses above until `locate`/`clip` run).

## Applied 2026-11-27 (branch correzioni-pyezviz)

Diff 1 (logout after cancellation, `logout_status`) and diff 2 (`end_cause`,
`control_status`, allowlist) are applied together with the block-19 announced words.
Diff 3 is not applied and is not needed: the physical tail check (H8c, 2026-11-27, 2 s
chunk at a file end) ended `complete`, no `empty_stream`; the two failures of the checked
day were tail chunks of about one minute. See `docs/native-session-lifetime-audit-2026-11-27.json`.
