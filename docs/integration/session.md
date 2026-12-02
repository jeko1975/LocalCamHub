# Native session API (`session` family)

Module: `camera_native_session_api.py` (`SessionApi`, `device_info`, `device_info_v30`,
`device_info_v40`, `parse_v30`, `activation_request`, `activate_device`). Tests:
`test_native_session_api.py` (loopback fake camera, no DLL). Capture:
`tools/session_sdk_capture.py` -> `test_session_sdk_fixtures.json`. Coverage:
`docs/coverage/session.json` (6 sdk_compared, ActivateDevice not done).

## Handles

`SessionApi` keeps integer user IDs (lowest free index from 0, as the SDK's first login)
over `camera_native.Session`. Return conventions follow the SDK: `-1`/`False` plus
`runtime.get_last_error()`. Native exceptions are mapped only where the SDK code was
measured (7 connect failure, 9 peer closed, 10 timeout, 11 bad data, 1 wrong password,
17 invalid input); an outcome without a measured SDK code re-raises the native exception.

## Device-info structures (measured byte for byte)

The SDK fills `NET_DVR_DEVICEINFO` (54 bytes), `_V30` (80) and `_V40` (344) from the
252-byte second login reply only; it sends no other command. Reply bodies with value
`255 - offset` and `offset * 7 + 13` gave the mapping (output <- reply offset):

- serial 0:48 <- 4:52; 48 <- 55, 49 <- 56, 50 <- 57, 51 <- 52, 52 (channels) <- 53,
  53 (start channel) <- 54 (V1 ends here);
- V30: 54 <- 59, 55 <- 60, 56 <- 62, 59 <- 63, 60 <- 64, 61 <- 65, 62 <- 52 (wDevType low
  byte), 64 <- 68, **65 = reply[69] XOR 0xC0**, 66..69 <- 70..73, 70..74 <- 75..79,
  75 <- 81, 76 <- 83, 77 <- 82, 78 <- 86, the rest zero;
- V40 tail: 82 <- 80, 88 <- 124, 90 <- 125, 92..95 <- 131..128 and 96..99 <- 135..132
  (big-endian DWORDs stored little-endian), 100 <- 136, 103 <- 139,
  **104 = reply[104] AND 7**, 105 <- 140, the rest zero.

The derived bytes were confirmed bit by bit (`derived_v40_bytes` in the fixture).
`parse_v30` names only the public V30 fields callers use.

## Measured checks reproduced

- second reply fourth header word with high byte < 4 -> error 11 (session released);
- second reply byte 73 bit `0x40` -> error 154 (session released);
- `Logout`/`Logout_V30`: one `0x10100`, empty tail, 32 bytes; second call 47, never-used
  id 17;
- `TestDVRAlive`: one `0x10200`, empty tail, new connection; ACK -> TRUE, status 0/2 or a
  closed connection -> FALSE with 7; unknown id 47;
- asynchronous `Login_V40`: id returned at once, callback `(id, 1, V30 info, user)`;
- `SDKChannelToISAPI` (stdxml family, implemented here): identity for 0..64 in both
  directions with start channel 1, unknown user -1/47.

## Differences and limits

- The handshake is the native `05013d4b00000001` form with zero MAC (accepted by real
  cameras); the SDK sends `...0101` and its MAC. Header bytes 24:30 of later requests
  therefore differ from the SDK's by construction; the auth word follows the same elapsed
  seconds as the SDK's since 2026-11-27 (section below). The SDK form, its timed auth
  word and its re-login on 151/30/34 are available opt-in as
  `camera_native_session_v2.SessionV2` (`SessionApi(session_factory=SessionV2)`), see
  `session-lifetime.md`; it is not the default until the physical check passes.
- Native is stricter: null session id, first channel outside 1..64 or more than 4 channels
  are refused by `camera_native.Session` (the SDK accepts them).
- Only port 8000 (the native transport's port).
- The asynchronous failure callback form, multi-channel `SDKChannelToISAPI` layouts and
  the meaning of error 154 were not measured.
- `ActivateDevice` (initial password, destructive class): the first request (`0x117100`,
  null session, 140-byte RSA DER) is serialized and its shape compared; the SDK then sent a
  16-byte second packet whose derivation needs the unmeasured reply. `activate_device`
  refuses without `_allow_destructive=True` and, even with it, raises before sending.
- Nothing here was run against a physical camera.

## Corrections from the pyEzvizApi comparison (2026-11-27)

Applied in `camera_native.py` (so in every `camera_native.Session`, including
`camera_native_control_session` and the native settings in production), verified on the
loopback bench against HCNetSDK V6.1.9.4 (`tools/native_timed_word_bench.py`, synthetic
values) and on loopback fakes; not yet on a camera.

- **Timed auth word (R1).** `...0001` sessions sign every request with
  `fold(AES4(seed + 2*command)) + session id + elapsed`, where `elapsed` is the whole
  tick seconds (GetTickCount64 // 1000) since the second login reply, as pyEzvizApi's
  "addend = session id + delta" and as the SDK's own `...0101` word. Bench: with a fake
  whose first-reply word is the session id and whose second-reply word is the SDK's MAC
  mask, the SDK's and the native word were identical at 0, 4, 12 and 18 s after login
  (frozen word equal only at 0 s). Real C6N/C90: the frozen word got 151 at 10/30/60/300 s
  (`native`, `native-keepsock`); `native-timed` is the variant to run now.
  `Session.timed_auth = False` keeps the October frozen word for that comparison only.
- **Status 151 on a read** is `NativeSessionInvalid` (outcome `session_invalid`, never
  "unsupported"); `read_config` logs in once more and reads once more (reads only; SETs and
  movements are never resent). `SessionV2` keeps its own re-login.
- **Replies (R9/R10).** `Wire.frame()` accepts size word 0 only with `short_ack=True`
  (the measured search ACK, `files()`) or for statuses 151/30/34, which come first
  whatever the size; a read with a status other than 1 is an error carrying the status.
  `read_ack` (PTZ and ability ACKs) uses the single classifier
  `camera_native_header_reply.classify`: size 16 only, second word ignored, fourth word 0
  or 5. Status -> SDK error map: `camera_native.SDK_STATUS_ERRORS`.
- **Logout (R5).** Its reply status is kept in `logout_status` (None = no reply) and a
  value other than 1 is logged; it never fails the finished operation. The logout is sent
  even after `stop` was set (before, `Wire.check` refused it and the session stayed open).
- **Serial (R11).** The serial of the second login reply (bytes 4:52) is kept in
  `login_serial`; a row with a `serial` that is neither equal nor the suffix of it is
  refused with "La telecamera a questo indirizzo non è quella configurata." after logging
  the new session out. Rows without a serial are not blocked. `native_recordings` applies
  the same check after `SessionV2` logs in.
