# Session lifetime: why native sessions die after ~5 s and what the SDK does instead

Status 2026-11-27: **bench mechanism found, physical check pending.** Modules:
`camera_native_session_v2.py` (`SessionV2`, opt-in), `camera_native_auth_sdk.py`
(`sdk_auth_word`, Apache-2.0 like `camera_native_auth.py`), `camera_native_keepalive.py`
(`Keepalive`, opt-in). Bench:
`tools/session_lifetime_bench.py` -> `test_session_lifetime_sdk_fixtures.json`. Tests:
`test_native_session_v2.py`, `test_session_lifetime_check.py`. Owner tool (not run yet):
`tools/session_lifetime_check.py`. Nothing in production uses the new modules.

## The problem

On a real C6N a native-handshake session (`camera_native.Session`, `...0001` login)
answered wire status **151** to every request from about 5 s after login; TestDVRAlive
did not help (`tools/physical_read_check.py`, `fresh`). The original SDK, used through
the read-only relay of the same check, kept working with one `uid`.

Status 151 is the SDK's "invalid communication" error (bench: a login refused with
first-reply status 151 gives SDK error 151 with that meaning).

## What the original SDK does (loopback bench, black-box only)

All values synthetic, HCNetSDK V6.1.9.4 against `tools/sdk_oracle.FakeDevice`; nothing
disassembled, no camera contacted. Reproduce with
`python tools/session_lifetime_bench.py --sdk-dir <SDK folder>`.

1. **Slow keepalive only.** The login connection is closed after the second exchange and
   every request opens its own connection. Left idle (75, 250, 270 and 320 s runs), the
   SDK sends TestDVRAlive (`0x10200`, empty tail) **120 s after login and every 120 s**,
   nothing else. The cadence is fixed from login: a GET at 60 s or a caller's alive at
   100 s did not move the beats, nor did a re-login at 120 s; a 151 reply to a beat makes
   the SDK log in again, a closed connection is ignored. Hypothesis (b) is therefore true
   in form but cannot explain a refusal **5 s** after login: the first beat comes at
   120 s. `camera_native_keepalive.Keepalive` reproduces the schedule.
2. **Timed auth word** (hypothesis (a) in a different shape). With its own `...0101`
   login the SDK signs every control request with

       auth = fold(AES4(seed + 2*command + mask(session, mac), challenge[:16]))
              + base + elapsed                                         (mod 2^32)

   - `AES4`/`fold`: the four-round transform of `camera_native_auth` (pyEzvizApi);
   - `mask(session, mac) = sum(mac[i] & ((session >> 5*i) & 0xFF), i = 0..5)` - the
     pyEzvizApi mask term (rev 06d77835) with the client MAC, which is also written in
     header bytes 24:30 of every request and in the login prefix;
   - `base` = second header word of the **first** login reply (the word before the
     `0x01000063` status). The second reply's header words (the native "seed") do not
     enter; neither does the session id as an addend;
   - `elapsed` = whole seconds of the Windows tick counter (GetTickCount64 // 1000,
     not wall-clock seconds: in 10 trials around a second boundary the tick counter matched 9 exactly and the 10th within the sampling race of the measurement, wall-clock seconds contradicted 5) since the second login reply
     (a 2 s delay between the two replies did not count);
   - `seed` = 0 after every login, then the second header word of each **16-byte
     status-1 reply to TestDVRAlive**. GET/SET replies, replies with a body and other
     statuses leave it unchanged; a re-login resets it to 0.

   69/69 requests matched with zero residual (3 challenges, 6 session ids incl. null,
   7 command words in both control families, delays 0-2.5 s, alive-reply words up to
   `0x80000000`, base values with wrap-around); earlier runs added delays up to 8 s.
   The word therefore **changes every second**, while the native `auth_word` is frozen at
   login. A camera that checks the word against its own clock with a few seconds of
   tolerance would accept a native request for ~5 s and then answer 151 - exactly the
   physical symptom. This is the leading hypothesis; only the physical check can confirm
   it.
3. **Re-login on 151/30/34.** Sweep of control-reply statuses 0..299 (plus 1000, 1001,
   `0x01000097`, `0x97000000`): only 151, 30 and 34 make the SDK log in again (new
   connection, new RSA key, both exchanges, **no logout of the old session**) and resend
   the request signed for the new session; at most three attempts, with a re-login after
   each refused one (so three re-logins when all fail), then the status is reported
   (errors 151, 47, 55). TestDVRAlive is not resent: one re-login and TRUE. Logout never
   re-logs in. If the re-login itself fails the call fails with the re-login's error
   (10 / 11) and the old session stays in use. So even if the camera expires sessions,
   an SDK `uid` looks long-lived to its caller.
4. **Login form.** Prefix `05013d4b 00000101` + client IPv4 reversed + client MAC +
   `6f00`; the proof packet is byte-identical to the native one when the salt is 64
   non-NUL characters (real cameras: both clients log in, so their salts qualify). With
   the bench's old 14-byte NUL-padded salt the SDK's second proof value differs, which is
   why `TimedLogin` in the bench uses a 64-character salt.
5. **MAC choice.** The MAC of the local adapter holding the connection's source address
   (checked on this host's own adapter addresses only, no other device); for a loopback
   source the first adapter of the GetAdaptersInfo list.

Deliberate difference (2026-11-27 review): after each successful re-login `SessionV2`
logs the replaced device session out - one 0x10100 signed for the old session, on a
separate connection with its own 2 s budget, never resent, outcome ignored - so repeated
re-logins do not accumulate open sessions on the camera; a re-login refused for its lens
layout releases its own new session the same way. `close()` suspends re-login until the
next `login()`. `camera_native_alt_reads.shape_read` and `camera_native_ezviz_isapi`
read the first reply through the same re-login-aware connection.

Production microSD path (owner decision 2026-11-27, the only exception to "no hooks
before 100%"): `native_recordings.session` - and so `list_events`, `download_raw` and
the `sd_recordings.worker_main` operations that call them - logs in with `SessionV2`.
Search and download code are those of `camera_native.Session`, inherited unchanged; the
re-login can resend only the search or the download OPEN (first reply of a connection
with one request), never START, keepalives or anything after media blocks.
`test_native_sd_session_v2.py` checks it on a loopback fake that refuses a frozen word
after 5 s. Physical confirmation is the coordinator's read-only check.

`SessionV2` reproduces 2-5 (`Keepalive` reproduces 1) and was byte-identical to the SDK on the bench: login packet 1
(except the random RSA key), proof packet, TestDVRAlive, GET time, a GET after an alive
seed, logout (auth within the same tick second), MAC choice, and identical request /
re-login / session-id sequences for every status case
(`test_session_lifetime_sdk_fixtures.json`, `identity` and `relogin`). The stored
samples use the null session id so the bench host's MAC never enters a stored value.

## Physical verification (owner, read-only, later)

Not run: the cameras are under a separate write test. Run one camera at a time, with the
owner's go-ahead, when nothing else talks to that camera.

```
python tools/session_lifetime_check.py --ini <ip_cameras.ini> --camera <name> \
    --output <folder outside the repo>\session_lifetime_<camera>.json --owner-go-ahead \
    --variants native,native-timed,v2-strict,v2,v2-sdk --schedule 10,30,60,300
```

Per variant: login, idle (nothing sent) to 10, 30, 60 and 300 s after login, one GET of
the device time (`0x20500`, NET_DVR_GET_TIMECFG) at each checkpoint, logout. The guard
allows only the camera's address on port 8000 and only the words login `0x10000`,
logout `0x10100`, TestDVRAlive `0x10200` and GET time `0x20500` (checked at import
against `physical_read_check.DENIED`). About 22 minutes per camera with the four variants (`v2-sdk` also sends the background alive at 120 and 240 s).
Then repeat once with `--alive-before-get --variants v2-strict` to see the alive seed.

| Variant | Expected if the timed-word hypothesis is right | If it is wrong |
| --- | --- | --- |
| `native` | 151 at every checkpoint (>= 10 s) - the baseline (C6N, C90 2026-11-27: confirmed; `native-keepsock` the same, `native-onesock` no reply) | (same) |
| `native-timed` | status 1, 24-byte body at 10/30/60/300 s (the `...0001` login with the timed word, 2026-11-27) | 151 from ~5 s: the `...0001` form needs something else |
| `v2-strict` | status 1, 24-byte body at 10/30/60/300 s, 0 re-logins | 151 from ~5 s: the camera expires sessions anyway |
| `v2` | status 1 everywhere, 0 re-logins | status 1 everywhere, re-logins > 0 (the SDK's own workaround) |
| `v2-sdk` | as `v2`; keepalive results `1, 1` | as `v2`; if only this variant survives 300 s without re-logins, the camera needs the alive (with its seed) |

Also look at: the login result of `v2-strict` (a refusal means the camera does not take
the `...0101` form from this client - then stop), `reply_word` of the alive replies
(nonzero = the seed really rolls on cameras), and whether the second header word of the
first login reply looks like a counter. Results stay outside the repository; record only
the outcome table here and in `docs/SDK_COVERAGE.md`.

Decision after the check:

- `v2-strict` keeps the session: switch native sessions to `SessionV2` (diff 1 below) and
  drop the per-batch login of `physical_read_check.fresh`.
- only `v2`/`v2-sdk` keep it: still adopt `SessionV2` (it does what the SDK does); one login per
  151 is the SDK's own cost.
- neither: keep the per-batch native login and report the open question.

## Proposed diffs for files this work did not touch

1. `camera_native_session_api.py` (allowed but left unchanged to keep the default):
   ```diff
   -    def __init__(self, runtime=None, session_factory=_RecordingSession):
   +    def __init__(self, runtime=None, session_factory=_RecordingSession):
   +        # After the physical check: session_factory=camera_native_session_v2.SessionV2
   +        # (it records login_frames itself).
   ```
   Already usable today: `SessionApi(session_factory=SessionV2)` (tested).
2. `camera_native.py`: none required; `SessionV2` overrides `login`, `wire` and `command`.
3. `tools/sdk_oracle.py` docstring and `SyntheticLogin`: replace "an auth word that does
   not follow camera_native_auth.auth_word" with a pointer to `camera_native_auth_sdk`,
   and default the salt to 64 characters:
   ```diff
   -                body = key.encrypt(self.challenge, padding.PKCS1v15()) + b'synthetic-salt'.ljust(64, b'\0')
   +                body = key.encrypt(self.challenge, padding.PKCS1v15()) + b'5a' * 32  # 64 chars: SDK proof == native
   ```
   Capture scripts could then compare the auth word and bytes 24:30 too.
4. `docs/SDK_COVERAGE.md`, session row: add "session lifetime: SDK mechanism measured on
   the bench (timed auth word, re-login on 151/30/34, TestDVRAlive every 120 s), `SessionV2`
   byte-identical on the bench, physical check pending".
5. `tools/physical_read_check.py` `fresh()`: after a positive check, use
   `SessionApi(session_factory=SessionV2)` and one login per camera.
