# Open-source interoperability references — 2026-10-24

This review supports the native adapter investigation. It is not evidence of a
complete HCNetSDK replacement. Production keeps the official SDK for internal
settings until the owner's full coverage and verification requirements are met.
Public projects were read as text at the revisions below; no external tests,
installers or camera commands from them were executed. No vendor binaries or
headers were downloaded into either repository.

| Project / inspected revision | Useful material | Limits and decision |
| --- | --- | --- |
| [pyEzvizApi](https://github.com/RenierM26/pyEzvizApi/tree/06d7783509da10ced86cd04c1ae842a996b08070), Apache-2.0 | `pyezvizapi/hcnetsdk.py`: native command-port framing/authentication, selected configuration codecs, Wi-Fi scan/status, playback request models, and STDXML tunnel builder; revision updated on 24 October | Highest priority for protocol comparison. The inspected module contains 593 Python function declarations, including helpers and properties; this is **not** 593 implemented or verified SDK APIs. Many high-level operations remain request models or require device-specific traces. The application already cites an earlier revision for authentication; compare new material selectively rather than replacing its adapter wholesale. |
| [go2rtc](https://github.com/AlexxIT/go2rtc/tree/c245815e75e2a5fd60b4290f12bfc04e55a984d3), MIT | `pkg/isapi/client.go`, `backchannel.go`: ISAPI talk channel lifecycle and RTP audio payload forwarding; `pkg/tapo/backchannel.go`: Tapo backchannel | Useful for lifecycle/pacing and browser interoperability. Inspected ISAPI branch selects G.711 A-law or mu-law at 8 kHz; it does **not** complete the AAC command-port talk requirement. It also requires working ISAPI endpoints on the actual device. |
| [pyHik](https://github.com/mezz64/pyHik/tree/bc2c0dff65295a70f0af6e7914219525d37023b4), MIT | `pyhik/hikvision.py`: event stream, recording search/download and callbacks; `pyhik/isapi.py`: capability/storage/stream configuration queries | Useful for structured event parsing and independent comparisons where ISAPI is available. It is an HTTP/ISAPI client, not the complete binary protocol on port 8000. |
| [hiktools](https://github.com/MatrixEditor/hiktools/tree/ae0a8e37ec0709340298f68d93a66c66476b1ed4), MIT | `hiktools/sadp/client.py`, message codecs and packet/dissector material | Useful for discovery response interpretation and synthetic SADP fixtures. Raw layer-2 support is documented as Linux-only and cannot be assumed to run on the Windows server. Firmware extraction and password-reset material are outside this work's discovery requirement and were not exercised. |
| [PyTapo](https://github.com/JurajNyiri/pytapo/tree/088d14fc9873351ab0e1bb86267b57d51451ecb2), MIT | `media_stream/downloader.py`, session/crypto modules and TPAP transport: SD transfer request, playback fallback, progress throttling and bounded stream handling | Reference for the separate Tapo provider. Its encrypted media protocol differs from Hikvision; its speed claims do not establish performance for EZVIZ. No Tapo device is available in the owner's network, so hardware compatibility remains unverified. |
| [hikvision-intercom](https://github.com/TimLuist1/hikvision-intercom/tree/04b2e4941f606d174f08daae6c9d3336e217b566) | `docs/PROTOCOL.md`: separation of RTSP, SDK control and private intercom transports; STDXML endpoint examples | The integration explicitly uses and bundles the proprietary SDK. It is a useful protocol note, **not** an SDK-free implementation. GitHub reports no recognized standard SPDX licence; no code is incorporated. |
| [hikvision_next](https://github.com/maciej-or/hikvision_next/tree/f6dac0dabb26281cf6e287181621ffbead573ce9) | ISAPI model/client structure and integration examples | No root licence file was found in the inspected tree; documentation/behaviour reference only, no incorporation. Not a binary SDK replacement. |
| [loozhengyuan/hikvision-sdk](https://github.com/loozhengyuan/hikvision-sdk/tree/540af54696c2770ab590652c9dfea61631507d52), GPL-3.0 | Small Go ISAPI model/client reference | Archived repository. Its name does not mean it replaces HCNetSDK; inspected files concern HTTP device info/capabilities/time. No code incorporated. |

## Concrete leads

1. **STDXML without the DLL.** pyEzvizApi builds the `0x117000` command-port
   tunnel with eight reserved bytes, a request descriptor and request/input
   payload. Compare this serializer against a completely synthetic official SDK
   device, including lengths, errors and cancellation, before a bounded GET-only
   check on the owner's first camera. A tunnel's existence is not evidence that
   every ISAPI endpoint is supported. The inspected implementation's
   `succeeded=bool(output)` and marker-based response extraction must not become
   our success criterion: a nonempty XML/JSON error remains a failure. Require
   mapped transport status plus parsed ISAPI status, bounded schema/offsets and
   a GET allowlist before any physical check.
2. **Wi-Fi AP selection remains unverified.** The same project exposes a BSSID in
   the add-device `netConfigAndVoiceFileUpload` request. Its documentation describes
   initial provisioning. It is **not** evidence that this endpoint can safely
   switch an already connected camera between APs sharing an SSID. Separately,
   the legacy `NET_DVR_WIFI_CFG` interface MAC must not be treated as the target
   AP's BSSID. Do not invoke these writes during recovery.
3. **Audio.** Use go2rtc as a reference for lifecycle/cleanup, retaining the native
   AAC and continuous encoder work where the camera advertises AAC. Do not change
   a camera codec or emit audio merely to make a reference implementation work.
4. **Events and discovery.** Build synthetic fixtures from documented ISAPI/SADP
   shapes, preserving the existing authorization, pinned destinations, bounded
   XML parsing and protected configuration. External sample code is not an
   exemption from those checks.
5. **Tapo.** Keep the provider separate. Review download versus playback selection,
   stream completion, busy errors and reduced progress-probe frequency; verify
   against offline fixtures before hardware becomes available.

No reviewed project establishes parity for all 815 exported reference NET_DVR
APIs and all 1,999 configuration identifiers. This was a targeted review, not an
exhaustive proof that no other implementation exists. Licence labels above are
the inspected repositories' metadata; any future code reuse requires keeping
the actual file notices and checking their scope. No external implementation was
incorporated by this review.

# Update — 2026-11-27: pyEzvizApi ideas and other projects

Owner request: use the pyEzvizApi ideas in the native library. Four sub-agents read
[pyEzvizApi](https://github.com/RenierM26/pyEzvizApi) (Apache-2.0) as text at the commits
cited below. They did not clone it, download archives or run its code. Each idea was
re-implemented and compared with the original HCNetSDK V6.1.9.4 on the loopback bench
(`tools/sdk_oracle.py`, synthetic login, black box). No camera was contacted by the
sub-agents. Nothing is wired to a server route or worker; the changes proposed for
production files are exact diffs in `docs/integration/pyezvizapi-*.md`, decided by the
main session.

## Other projects checked again

- **KVision** and other Python/C# wrappers found in the same searches load the
  HCNetSDK DLL themselves (ctypes/P-Invoke). They document the SDK calls, but not the wire
  protocol, so they cannot replace the DLL.
- **hiktools**: SADP discovery only (see the table above). Already used for the enrolment
  discovery. It has nothing for port 8000.
- **pylocalapi**: no licence was found, so it was used for nothing, not even as a
  reference.
- No project found implements the complete port-8000 protocol. pyEzvizApi remains the
  only independent implementation of the command port, and it covers a subset of it.

## Idea -> source -> our module -> bench evidence

| Idea | pyEzvizApi source | Our module | Evidence / outcome |
| --- | --- | --- | --- |
| Keep the login connection open while queries run | PR #304, `hcnetsdk.py@7f8172d` | none (`tools/session_lifetime_check.py` variants `native-keepsock`/`native-onesock`) | **Not adopted.** The SDK closes the login socket at once (RST). Physically refuted on C6N and C90: `...0001` sessions get status 151 from 10 s even with the socket open. Only `SessionV2` (`...0101` login, timed auth word) lasts 300 s (`docs/native-session-lifetime-audit-2026-11-27.json`) |
| SDK over TLS on the login port (`byHttps`) | `hcnetsdk.py@a72e4be`, `streaming/local/hcnetsdk/authentication.py@57be4a4` | `camera_native_session_tls.py` | Same as the SDK on the bench (TLS 1.3 + 0101 login). Pinned certificate, no fallback to cleartext. Camera support unknown (8443 not probed) |
| Full header required, no short ACK as success | PR #304, `hcnetsdk.py@a72e4be` (`allow_short_ack=False`) | `camera_native_reply_header.py`, `camera_native_header_reply.py` (two helpers, one to be kept) | SDK error 43 on size word 0/8/15 with status 1 for 0x30203, 0x11000, 0x110040. Proposed `Wire.frame` diff |
| Raw device code of a header-only refusal | PR #304, merge `22ddb908` | `classify()['device_status']`, proposed `AbilityError.device_status` | The SDK ignores the second header word; the status table is identical for the three commands |
| Local PTZ frame 0x30203, ACK (16,1,1,0), stop only after an ACKed start | PR #457, merge `f24b7419` | `camera_native_ptz` (unchanged: already equal) | Byte for byte equal to the SDK. The October stop refusal (status 14 → SDK error 11) is a camera answer |
| Status 151 is session invalidation | PR #304 | `camera_native_session_v2.RELOGIN_STATUSES` (unchanged) | The SDK logs in again and resends twice on 151/30/34 |
| ECDH/ChaCha20 local stream | `streaming/local/ecdh.py@57be4a4` | none | **Not applicable**: EZVIZ direct-local protocol with keys from the cloud; the SDK only offers RSA |
| microSD download end causes, advertised header words | PR #420, `streaming/local/playback.py@e4af41ec` | `camera_native_sd_improvements.py` (`StreamReceiver`, `TransferReport`) | 34 SDK cases, 0 differences. The SDK reports 100 only after the end block, and 200 / error 9 on a closed connection. Explains the historical `incomplete_transfer` failures as hypotheses only |
| Contiguous MPEG-PS framing and PTS span | `streaming/media/mpegps.py@e4af41ec` / `@57be4a4f` | `camera_native_sd_improvements.inspect_program_stream`, `camera_native_stream_remux.py` | Synthetic PS tests (the SDK validates nothing) |
| Logout also after cancellation, status recorded | PR #423, `streaming/local/sd_session.py@57be4a4f` | `close_releasing` + proposed `camera_native.Session.close` diff | `NET_DVR_Logout` returns TRUE for every reply. Production skips the logout once `stop` is set |
| Identity check after login | `sd_session.py@57be4a4f` | `login_serial`, `identity_matches` | Unit tests only; needs a stored serial per camera |
| SD search framing (25/27/26, 80-byte records) | PR #422, `streaming/local/recordings.py@7e4d8114` | `SearchReceiver`, `catalog_anomalies` | Same framing as production. The SDK passes duplicate, reversed and out-of-range records through |
| IMKH v1.1 header, IDMX RTP records | `streaming/media/header.py`, `streaming/local/packets.py@57be4a4f` | `camera_native_stream_header.py` (Apache-2.0, attribution in `third_party/pyezvizapi/NOTICE`) | Upstream fixtures reproduced with their SHA-256 |
| Golden stream fixtures; RTP timing and RFC 3640 AAC | PR #287 (merge `346d17c3`), PR #309 (merge `e8dd87ca`) | `camera_native_stream_remux.py`, `camera_native_rtp.py` | SDK preview callback = bytes received. `SetESRealPlayCallBack` returns TRUE but gives no ES record; the SDK's RTSP data plane remained unmeasured (14 variants) |

Not taken from pyEzvizApi:
- their success criteria (`succeeded=bool(output)`, acknowledged logout as success);
- no keepalive during SD downloads;
- the deadline shared with the logout;
- AES decryption of video NALs;
- sentinel resynchronisation;
- FFmpeg timelines.

## Conclusion

The pyEzvizApi ideas made no "not done" entry disappear by themselves:
- PTZ and GET1040 were already equal to the SDK;
- the session idea was refuted on the cameras;
- the useful material is diagnostics (SD end causes, short ACKs, raw refusal codes)
  and stream parsing.

Production keeps the owner's rule: native only for image, encoding, speaker and
recording, with the microSD path on `SessionV2`; the DLL is removed only at 100%
coverage (`docs/SDK_COVERAGE.md`).
