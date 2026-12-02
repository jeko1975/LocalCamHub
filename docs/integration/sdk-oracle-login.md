# Synthetic login of the original SDK on the loopback bench

Status 2026-11-27: **working**. `python tools/sdk_oracle.py --sdk-dir <SDK folder>` prints
`login ok`. The reply shape comes from one read-only C90 login observed through the
login-only relay by the coordinator (raw bytes kept outside the repository);
`tools/sdk_oracle.SyntheticLogin` implements it with invented values. This page records
the facts and the measurements made while it was blocked, so nobody repeats them.

## What HCNetSDK V6.1.9.4 sends

First packet: family `0x5a000000`, command `0x10000`, 224 bytes. Body prefix
`05013d4b 00000101`, client IPv4 reversed, client MAC (6 bytes), `6f00`, user name padded
to 48 bytes, PKCS#1 RSAPublicKey DER (1024 bit). The native client sends
`05013d4b 00000001` and zeros instead of the MAC; real cameras accept the native form.

## Reply shape the SDK accepts

| Reply | Header (16 bytes, BE words) | Body |
| --- | --- | --- |
| first | size, any word, **status `0x01000063`**, 0 | 128-byte RSA-PKCS#1 v1.5 challenge + 64-byte password seed (192 bytes) |
| second | size, auth seed, status 1, **fourth word with high byte >= 4** (C90: `0x05000000`) | **252 bytes**: session id 0:4, serial 4:52, then the device-info bytes mapped in `docs/integration/session.md` |

Measured on the bench (this branch, `tools/session_sdk_capture.py`, `tools/runtime_sdk_capture.py`):

- second reply fourth word `0`, `1`, `0x01000000`, `0x02000000`, `0x03000000` -> error 11;
  `0x04000000` .. `0xff000000` -> accepted;
- second-reply byte 73 with bit `0x40` set -> error 154 (all other single bytes of two
  synthetic patterns are accepted); the SDK accepts a null session id and any channel
  count / first channel;
- first-reply status words: 99 (`0x63`) and `0x01000063` are success; most other values
  map to an SDK error (identity for most codes, a table for 0..100: e.g. 3 -> 11 after a
  resend, 4 -> 2, 13 -> 23, 23 -> 49, 39 crashes the SDK) - full table in
  `test_runtime_sdk_fixtures.json` (`login_status_sweep.status_to_error_non_identity`).

## Investigation while it failed (for the record)

All with the first reply status word 1, the native client's shape:

- header word / status / fourth word variants (0, 1, `0x5a000000`, `0x63000000`, `0x5a`,
  `0x10000`, `0x101`, `0x01000000` x status 0/1/2/`0x01000000`/`0x10000` x fourth word
  0/`0x10000`/1): status 0, 1 and `0x01000000` -> 11, status 2 -> error 2, `0x10000` -> 65536,
  i.e. the status word is the device return code;
- body lengths 0..1088 filled with 0x00 or 0x01: 11 up to 1024 bytes, 43 above;
- in-process inline hooks on `libcrypto-1_1-x64.dll` exports (debug only, nothing written
  to disk): `RSA_private_decrypt` was **never called** - the SDK rejected the reply before
  decrypting, so challenge/salt/RSA-padding variants could not matter; a `recv` hook showed
  the SDK reading exactly the 16-byte header and the 192-byte body;
- the strings of `HCCore.dll` (`pefile`) show the private login next to ISAPI session login,
  `PRO_LoginHikDevice fail[err=%d]`, `register version is mismatch 1..4` and
  `decrypt challenge failed`, none of which were logged: the failing check was the status
  word, which the relay capture then identified as `0x01000063`.

## Limits of the bench (unchanged)

With its own `...0101` login the SDK's later control requests carry the client MAC in
header bytes 24:30 and an auth word that does not follow `camera_native_auth.auth_word`
(coordinator's measurement). Capture scripts compare tails, sizes, command words and the
channel at 30:32, never the auth word or bytes 24:30.

**Solved later the same day** (black-box, bench): see `docs/integration/session-lifetime.md`.
The word is `fold(AES4(seed + 2*command + mask(session, MAC), challenge)) + base + elapsed`
with `base` = second header word of the first login reply, `elapsed` = tick seconds since
login and `seed` = 0 until a TestDVRAlive reply supplies one; `camera_native_auth_sdk`
implements it and `camera_native_session_v2.SessionV2` is byte-identical to the SDK on the
bench. The notes below were taken before and are kept for the record; the second reply's
header word does not enter at all (seeds 0..8, 2^31, 2^32-2, 2^32-1 gave the same words),
so "seed + 2 added 1" was most likely the tick second advancing during that run.

Offline observations on that auth word (bench only, 2026-11-27, superseded):

- deterministic: two logins with the same synthetic values give the same word per
  command (`0x110040` -> `0xcdfaedcb`, `0x110020` -> `0x1a2cbe45` with challenge
  `0123456789abcdef`, seed 12345678);
- it changes completely with the challenge (`fedcba9876543210` -> `0x900ff019`,
  `0xf76703f5`), so the challenge is still the key material;
- it does **not** change with the session id (`01020305`), unlike the native word, which
  adds the session id;
- seed + 1 left it unchanged, seed + 2 added 1 to the later requests only: the seed
  enters roughly as seed/2 and not inside the block cipher input;
- no libcrypto AES function is called while the SDK builds a request (inline hooks), so
  the transform is internal to HCCore, like the native four-round variant;
- brute force over the native formula with keys (challenge, salt, HMAC outputs, digests),
  seeds (seed, seed/2, header words), command forms and addends found no match.

The family word low byte also
differs: on the bench the SDK sends `0x63000000` for `0x11000`, where earlier real-camera
traces and the native modules use `0x63000002`.
