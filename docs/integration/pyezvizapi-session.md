# pyEzvizApi ideas for native sessions: login socket, SDK over TLS, short replies

Status 2026-11-27: **bench measured, candidates on loopback, nothing hooked.** New files only:
`camera_native_session_tls.py` (`SessionTls`), `camera_native_reply_header.py`,
`tools/session_socket_bench.py` -> `test_session_socket_sdk_fixtures.json`,
`tools/session_tls_check.py` (owner-run, read-only), tests `test_native_session_tls.py` (20)
and `test_native_reply_header.py` (6). `camera_native.py`, `camera_native_session_v2.py`,
`native_recordings.py` and `tools/session_lifetime_check.py` are untouched (diffs below).

Sources (read as text, not run; Apache-2.0):

- PR #304 "Fix native discovery session lifetime on newer cameras", merged 2026-10-10,
  commits `7f8172d5003c2faba0bf85b8488da97fd16c6851` (keep the login connection open,
  `capabilities_error`) and `a72e4be2da8985a918c27c8fc24906cfaa63be32`
  (`allow_short_ack=False` for discovery queries), file `pyezvizapi/hcnetsdk.py`.
- `pyezvizapi/streaming/local/ecdh.py`, `session.py`, `hcnetsdk/authentication.py` at
  `57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772` (main, 2026-11-27).

## 1. What each mechanism is

| Mechanism | pyEzvizApi | Original SDK on the bench (V6.1.9.4) | Ours |
| --- | --- | --- | --- |
| Login form | `...0001` prefix, RSA-1024 + MD5-HMAC proof, auth word frozen at login (`to_frame(session_id, auth_seed, key)`) | `...0101` prefix + client MAC, same proof, auth word = f(session, command, challenge, MAC) + base + tick-seconds since login (+ alive seed) | `camera_native.Session`: `...0001`, frozen word. `SessionV2`: SDK form, byte-identical on the bench |
| Login TCP connection | PR #304: kept open until both discovery queries finished ("newer cameras invalidate the session when that socket closes"); queries on **new** connections | **Closed right after the second login reply** (abortive close: the device sees a reset), plain and TLS alike; every later request (GET, TestDVRAlive, logout) on its **own** connection, closed after its reply; nothing ever reuses the login connection (idle 2 s and 20 s runs) | `Session` and `SessionV2`: closed after login (orderly FIN), one connection per request. Physical (C6N, C90): `...0001` with the login socket kept open still 151 from 10 s; requests on the login socket get no reply |
| Session expiry | — | re-login on status 151/30/34, ≤ 3 attempts | `SessionV2` same (+ old-session logout) |
| TLS | HTTPSV40 = native binary protocol inside TLS, port 8443 (`dwSDKOverTLSPort`); EZVIZ app tries it first | `byHttps`=1 on `NET_DVR_Login_V40`: TLS (1.3 against Python) to the **login port given**, same `...0101` RSA login inside, every later request on a new TLS connection; self-signed certificate accepted without verification; plain device -> error 159. `byHttps`=2: TLS first, then plain TCP on the same port | `SessionTls` (new): SessionV2 over TLS, byte-identical to the SDK inside TLS; certificate pinned or verified by a caller context, never unverified, no plain fallback |
| ECDH | `ecdh.py`: EZVIZ direct-local stream (`libezstreamclient`, 9010/9020 path, receiver port 10105): P-256 key in the preview XML, AES-256-ECB unwrap of a ChaCha20 key, HMAC-SHA256 trailer; needs CAS device info (operation code, key) from the EZVIZ cloud | **never**: no elliptic-curve key in any login packet (plain, TLS, adaptive); the only key is RSA-1024 PKCS#1 | not applicable: different protocol, cloud-derived secrets |

Key points:

- The SDK does **not** keep its login socket open, and `SessionV2` (which also closes it)
  answered status 1 at 10/30/60/300 s on the real C6N and C90
  (`docs/native-session-lifetime-audit-2026-11-27.json`). So on those cameras a closed login
  connection does not invalidate a `...0101` session; PR #304's rule is not what the SDK
  does and is not needed for `SessionV2`.
- The main session's independent review (2026-11-27) found that the `...0001` auth word
  must also follow session id + seconds since login, while `camera_native` keeps it fixed:
  that, not the closed socket, is the primary explanation of the native 151 after 10 s.
  The coordinator's physical read-only check (C6N and C90, 2026-11-27) settled PR #304's
  hypothesis for the `...0001` form: `native-keepsock` (login connection kept open until
  logout, queries on new connections) still got status **151 at 10/30/60/300 s**, exactly
  like plain `native`; `native-onesock` (queries on the login connection itself) got **no
  reply** (network error). Keeping the login socket open does not avoid the 151 on these
  cameras; the time-dependent auth word is the cause (`SessionV2` works at 300 s).
- Physical difference left: the SDK closes with a reset, our `Wire.close()` with
  `shutdown` + FIN. `SessionV2` survived 300 s with FIN, so no change is proposed.

## 2. Candidate: `camera_native_session_tls.SessionTls`

`SessionTls(row, port=8443, pin_sha256=... | tls_context=..., **SessionV2 options)`.
Only the transport changes: MRO places a TLS transport after `SessionV2`, so SessionV2's
own handshake, request connections, re-login, resend rules and old-session logout run
unchanged inside TLS. Rules:

- a pin (SHA-256 of the DER certificate, `certificate_fingerprint`) or a caller
  `ssl.SSLContext` is required; a context with `CERT_NONE` is refused unless pinned; the
  pin is checked before any login byte; a mismatch is a non-retryable `NativeError`;
- only `(host, port)`: no port-8000 fallback, no `byHttps`=2 plain retry (the SDK's
  adaptive mode would silently downgrade);
- `wrap=` hook sees the plaintext socket (used by the read-only guard);
- per-camera pin: without `pin_sha256` the row's optional `tls_sha256` (`ip_cameras.ini`,
  owner decision: the fingerprints read from the cameras' port 8443 are the fixed
  certificates) is the pin (`tls_pin_source` = `'row'`); `ip_cameras.normalize` accepts
  64 hex digits or colon pairs, stores lowercase without separators, refuses anything
  else; the field is kept on panel saves, never returned by `/api/ip-cameras`,
  `/api/streams` or API v1, and cannot be set from the panel. Still no route or worker
  uses `SessionTls`.

Bench (`tls_identity`, all true, first attempt): SDK login 1 (except the random RSA key),
proof packet, GET time, TestDVRAlive, logout identical to `SessionTls`; every connection
TLS; one request per connection. Loopback tests: login/GET/alive/GET/logout all over
TLS with the SDK auth-word check (0 bad words), re-login on 151 with old-session logout,
wrong pin refused with nothing sent, caller CA context accepted and system-CA context
refused, plain device on 8443 refused without fallback, configuration refusals.

Usefulness for our cameras is unknown: whether C6N/H8c/C90 open 8443 has not been
checked. PR #304 reports that on C1C/Gate/X80 TLS Ability8 returned 151 while plain
Ability8 worked, so TLS is not automatically better; the physical procedure decides.

## 3. Short ACKs and header-only refusals (`camera_native_reply_header`)

Bench (`short_replies`, GET time 0x20500 and GetDeviceAbility 8 / 0x11000, 14 header
shapes each):

| Reply header (size word, 2nd word, status) | SDK |
| --- | --- |
| size 0 / 8 / 15, status 1 or 13 | error **43**, no resend: not a header-only reply |
| any size (0, 8, 16), status 151, 2nd word 0 or 151 | re-login and resend, 3 requests, 4 logins, error 151 |
| 16, status 13 (2nd word 0 or 13) | error 23 |
| 16, status 23 | error 49 |
| 16, status 1, no body | GET time error 6; GetDeviceAbility **TRUE** with empty output |

So a72e4be's rule (a short header is never a capability rejection) matches the SDK;
7f8172d's condition "2nd word == status" does not (the SDK ignores the 2nd word).
`classify(header, command)` reproduces all 28 rows; `rejection_code` exposes the raw
status of a complete header-only refusal (the `capabilities_error` idea) and is never set
for short or relogin headers; `read_reply(wire, command)` refuses a short header before
reading anything else. The only accepted short ACK is the measured file-search ACK
(0x111040, size word 0, `camera_native.Session.files`). `SessionV2` already re-logs in on
151 whatever the size word, as the SDK.

## 4. Proposed diffs (coordinator decides; files not touched here)

1. `pyproject.toml` `py-modules`: add `"camera_native_session_tls", "camera_native_reply_header"`.
2. `camera_native.py` `Wire.frame` (today: size word 0 accepted for every request; the SDK
   gives error 43 except where measured):
   ```diff
   -    def frame(self):
   +    def frame(self,short_ack=False):
            header=self.read(16);size,family,status,command=struct.unpack('!4I',header)
   -        # The search acknowledgement is a fixed 16-byte packet with size word zero.
   -        if size==0:return family,status,command,b''
   +        # Size word zero is measured only for the search acknowledgement; status 151/30/34
   +        # is returned whatever the size so that SessionV2 can log in again.
   +        if size==0 and (short_ack or status in (30,34,151)):return family,status,command,b''
            if not 16<=size<=1024**2:raise NativeError('Intestazione SD non valida.')
   ```
   and in `Session.files`: `wire.frame(short_ack=True)`. `camera_native_session_v2._SessionWire.frame`
   would forward the argument. Needs the whole suite rerun (playback/config readers accept
   `size in (0, 16)` separately and would keep their own measured rules).
3. `camera_native_session_v2.py`: a transport hook would let `SessionTls` drop its MRO trick:
   ```diff
   +    def _connect(self, deadline, stop, idle):
   +        return native.Wire(self.host, deadline, stop, idle)
   ```
   used by `_SessionWire._open`, `bounded_wire` and `_release` (behaviour unchanged).
4. `camera_native_ability.py`: carry `rejection_code` (raw wire status) on the
   `RecordingError` of a header-only refusal other than 13, so callers can show it, as
   pyEzvizApi's `capabilities_error`, without treating it as "no capabilities".
5. `docs/SDK_COVERAGE.md` session row: "SDK closes the login connection after login and
   uses one connection per request, also over TLS (`byHttps`); `SessionTls` byte-identical
   on the bench; no ECDH in HCNetSDK; short-header handling measured".

## 5. Read-only physical procedure (coordinator, one camera at a time)

Never `c6n-a`; never `plate-a` 16:55-17:40; nothing else talking to
the camera; results outside the repository.

```
python tools/session_tls_check.py --ini <ip_cameras.ini> --camera <name> --owner-go-ahead \
    --output <folder outside the repo>\tls_<camera>_probe.json
```

Step 1 (probe): one TCP connect to port 8443 and one TLS handshake, no application byte.
Records `tcp_open`, `tls_accepted`, TLS version and the certificate SHA-256 (in the file
only). If the port is closed or TLS is refused: stop, record "no SDK-over-TLS".

Step 2, only if TLS was accepted and the owner confirms the fingerprint:

```
python tools/session_tls_check.py ... --pin <certificate sha256> --schedule 10,60 \
    --output <folder outside the repo>\tls_<camera>_session.json
```

Without `--pin` the camera's `tls_sha256` in the ini is used, if present; the result's
`pin_source` says `--pin` or `ini:tls_sha256`.
One `SessionTls` login, one GET time (0x20500) at 10 and 60 s, logout. The guard allows
only `(camera, 8443)` and, inside TLS, only login 0x10000, GET time 0x20500 and logout
0x10100 (checked against `physical_read_check.DENIED`); no TestDVRAlive, no write.
Expected: login ok, status 1 with a 24-byte body at both checkpoints, 0 re-logins. A
login refusal means the camera does not accept the SDK form over TLS (stop there).

PR #304's hypothesis on the `...0001` form needs no further physical run: the
coordinator's `tools/session_lifetime_check.py --variants native,native-keepsock,native-onesock`
on C6N and C90 gave 151 / 151 / no reply (section 1).

## 6. Taken from where (for docs/SDK_OPEN_SOURCE_RESEARCH.md)

- Keep the login connection open while queries run -> PR #304 / `hcnetsdk.py@7f8172d`
  -> **not adopted**: the SDK closes it immediately and `SessionV2` lasts 300 s with it
  closed -> `tools/session_socket_bench.py` `login_socket*`; physically refuted for
  `...0001` on C6N and C90 (keepsock 151 from 10 s, onesock no reply).
- SDK over TLS (HTTPSV40, port 8443, `byHttps`) -> `hcnetsdk.py@a72e4be`
  (`discover_hcnetsdk_stream_details_for_login`, `ezviz_lan_login_candidates`),
  `streaming/local/hcnetsdk/authentication.py@57be4a4` -> `camera_native_session_tls.py`
  (re-implemented, no code ported) -> bench `tls_device_*`, `plain_device_*`, `tls_identity`.
- Full headers required for queries, no short ACK as rejection -> `hcnetsdk.py@a72e4be`
  (`allow_short_ack=False`) -> `camera_native_reply_header.py` -> bench `short_replies`
  (SDK error 43).
- Raw device code of a header-only capability refusal (`capabilities_error`) ->
  `hcnetsdk.py@7f8172d` -> `Reply.rejection_code` (without their 2nd-word condition, which
  the SDK ignores) -> bench `short_replies`.
- ECDH/ChaCha20 local stream -> `streaming/local/ecdh.py@57be4a4` -> **not applicable**
  (EZVIZ direct-local protocol with cloud-derived keys; HCNetSDK sends no EC key) -> bench
  `keys` field of every login request (only `rsa_pkcs1`).

No pyEzvizApi code was copied, so `third_party/pyezvizapi/NOTICE` and `THIRD_PARTY.md`
need no new entry; the modules cite the idea sources in their docstrings.

## Applied 2026-11-27 (branch correzioni-pyezviz)

Diff 1 (pyproject), 2 (`Wire.frame(short_ack=False)`, forwarded by `SessionV2`), 3
(`SessionV2._connect`) and 4 (`rejection_code` in `camera_native_ability.exchange`) are
applied. `camera_native_reply_header.py` was a duplicate of `camera_native_header_reply.py`:
the latter (fuller SDK fixtures) was kept, corrected with this bench's rows (a size word
below 16 is error 43 also with status 13; only 151/30/34 come first) and its tests now
include the 28 `short_replies` rows. `SessionTls` is not hooked.

## 7. Connessioni TLS (SDK `byHttps`=1 vs `SessionTls`, 2026-11-27)

Why: on the C90 the read-only `SessionTls` run (section 5) logged in over TLS and then got
`NativeNetworkError` on every GET and no reply to logout; the first attempt had a TCP
timeout on 8443. The C6N answered at 10/60/300 s. pyEzvizApi, which keeps its login
connection open, had read the C90 over TLS an hour earlier.

Bench: `tools/session_tls_conn_bench.py` -> `test_session_tls_conn_sdk_fixtures.json`,
test `test_session_tls_conn.py` (loopback, no DLL). The fake device is a raw socket plus
`ssl.MemoryBIO` TLS server (TLS 1.2 as the C6N/C90 probes, plus one TLS 1.3 run, OpenSSL
session cache and tickets enabled), so the closing record and the TCP end are seen
separately. HCNetSDK V6.1.9.4 is driven only through its public API (`NET_DVR_Login_V40`
with `byHttps`=1, `GetDVRConfig` 118, `TestDVRAlive`, `Logout`); no disassembly, 127.0.0.1
only, synthetic values. Each scenario runs on a fresh device; the ServerHello of the login
connection or of the GET connection is delayed (1/2/4/6 s) or refused (FIN, reset, fatal
alert, silence) under three timeout settings plus the SDK defaults (separate process,
`SetConnectTime`/`SetRecvTimeOut` never called).

| Question | Original SDK | `SessionTls` today |
| --- | --- | --- |
| 1. Connections | login = 1 TLS connection (both exchanges), then **1 new TLS connection per request**; never two open at once; gap close -> next open 0-30 ms, no pause, also in a burst of 5 GETs | same (9 connections for login, 5 GETs, GET, alive, logout; one at a time; no pause) |
| 2. Login connection | closed by the SDK right after the second reply, never reused | same (closed right after login) |
| 3. Resumption | **none**: every ClientHello carries an empty ticket extension, no PSK; `session_reused` false on all connections, TLS 1.2 and 1.3; a full handshake per request | same (empty ticket, no `session=`) |
| 4. Close | **the SDK closes first, at once after reading the reply, with a TCP reset and no close_notify** (`reset_without_close_notify` on every connection, no record after the reply) | **FIN without close_notify** (`Wire.close`: `shutdown(SHUT_RDWR)` on the SSL socket) |
| Handshake timeout | = connect time: 3.0 s with `SetConnectTime(3000)`, 5.0 s with 5000, **3.5 s with the SDK defaults**; `SetRecvTimeOut` has no effect; the SDK then resets the connection | `min(5, remaining)` for connect and handshake |
| Retries | **none**: slow or refused handshake -> error 159 (at once for FIN/reset/alert, after the timeout for delay/silence), also with `SetConnectTime(3000, 3)`; `Login_V40` does not retry either | none (one `NativeNetworkError`) |
| Cipher offer | 31 suites, static-RSA suites included (TLS 1.3 offered) | 17 suites (Python default, no static RSA); on the fake both negotiate ECDHE-RSA-AES256-GCM-SHA384 |

Hypotheses of the C90 run, against the bench:

1. *limit on concurrent or close TLS connections*: the SDK opens them exactly as
   `SessionTls` does (one at a time, back to back): if the C90 limited that, the SDK would
   fail too; not a `SessionTls` difference.
2. *the login connection stays open and blocks the others*: neither keeps it open; but
   `SessionTls` ends it with a FIN without close_notify, the SDK with a reset (see 4).
3. *full RSA handshake per request is slow or refused*: the SDK does the same full
   handshake each time (no resumption offered), so `session=` is **not** proposed.
4. *close without close_notify keeps the camera's TLS slot busy*: the SDK does not send
   close_notify either, but it **resets** the TCP connection; `SessionTls` leaves a FIN
   (half-closed connection). This is the only transport difference measured.

Emulated devices (hypotheses, not cameras) on the same bench:

| Fake device with ONE TLS worker | SDK | `SessionTls` today | proposed close (reset) | close_notify + FIN |
| --- | --- | --- | --- | --- |
| freed by a reset or a close_notify, held 60 s after a plain FIN (`one_slot_stuck_after_fin`) | all ok | **login ok, every GET `NativeNetworkError` after 5 s, logout without reply** (the C90 picture) | all ok | all ok |
| freed only by a close_notify (`one_slot_freed_by_close_notify`) | login ok, every GET error 159 | GETs fail | GETs fail | all ok |

A device of the second kind would break the original SDK too, so it is unlikely in this
firmware family; the first kind reproduces the C90 run exactly and is fixed by closing as
the SDK does. The emulation does not prove that the C90 works like that: the physical
procedure below decides.

### Proposed diff (`camera_native_session_tls.py`, not applied here: branch tls-pin owns it)

Prepared on the module as of f9c46b3 (per-camera `tls_sha256` pin); `TlsWire` is unchanged
there, so the hunk is the same and `git apply --check` passes on that version.

```diff
--- a/camera_native_session_tls.py
+++ b/camera_native_session_tls.py
@@ -88,6 +88,12 @@
         self.sock = wrap(sock) if wrap is not None else sock
         self.tls_version = sock.version()
 
+    def close(self):
+        """Close as the SDK does over TLS: no close_notify, TCP reset (SO_LINGER 0) right
+        after the reply, not shutdown + FIN (tools/session_tls_conn_bench.py, HCNetSDK
+        V6.1.9.4, 2026-11-27). Callers have read their reply by then; nothing is resent."""
+        self.abort()
+
 
 class _TlsSessionWire(v2._SessionWire):
     def _open(self):
```

`camera_native.Wire.abort` already exists (SO_LINGER 0, no shutdown). Every `TlsWire`
user (`SessionV2` request connections, `bounded_wire`, `_release` logout) closes after its
reply or after an error, so a reset loses nothing; the plain-TCP `Wire.close` (FIN) is
unchanged, because `SessionV2` lasts 300 s with it on both cameras. With the diff applied
to a scratch copy, `test_native_session_tls.py` (15) and `test_session_tls_conn.py` pass;
on the bench the proposed close gives exactly the SDK's `reset_without_close_notify`.
Not proposed, because the SDK does not do it: TLS resumption (`session=`), `unwrap()` /
close_notify, a different handshake timeout (5 s vs the SDK's 3.5 s default is only more
patient), pauses or retries. The bench class `ResetCloseTlsWire` is the same change.

### Read-only physical repeat on the C90 (coordinator)

`tools/session_tls_check.py` now takes `--close reset|fin|notify` (how every TLS
connection, probe and session, is closed: `reset` = the module as it is since 422dbf4, as the
SDK, the default; `fin` = shutdown + FIN, the module before 422dbf4, through
`session_tls_conn_bench.FinSessionTls`; `notify` = close_notify + FIN). Until 2026-11-28
`fin` used the module's `SessionTls`, so after 422dbf4 it closed only the probe with FIN)
and `--settle <s>` (pause between probe and login), and records per GET its duration, the
TCP connect outcome and whether the request was sent. Guard unchanged: only
`(camera, 8443)`, only login 0x10000, GET time 0x20500, logout 0x10100.

Before: nothing else talks to the C90 (no microSD download, no LocalCamHub worker or
preview, no pyEzvizApi, EZVIZ app closed), at least 5 minutes since the last contact;
results outside the repository; the pin is the fingerprint already confirmed by the owner,
from the C90's `tls_sha256` in the ini or from `--pin` (with either, probe and session run
in the same invocation; a probe whose fingerprint differs from the pin makes the login
fail with the non-retryable certificate error, nothing sent).

1. `python tools/session_tls_check.py --ini <ip_cameras.ini> --camera <C90> --owner-go-ahead
   --close reset --settle 30 --schedule 10,60 [--pin <sha256>]
   --output <outside>\tls_c90_reset.json`. Stop if the probe has `tcp_open` false.
2. After 5 minutes: the same with `--close fin` -> `tls_c90_fin.json` (FIN close of probe and session).
3. Only if step 1 failed, after 5 minutes: `--close notify` -> `tls_c90_notify.json`.

Reading each GET (`checks[]`): `connects: [false]` = TCP refused or timed out (listener
not accepting); `connects: [true]`, `sent: []`, `seconds` about 5 = handshake stalled (TLS
worker busy); about 0 = handshake refused or reset; `sent: ["0x20500"]` with an error =
request delivered, reply missing (session or protocol, not transport); status 151 =
re-login (counted in `relogins`). Expected if hypothesis 4 holds: step 1 status 1 at 10
and 60 s, step 2 the old picture. If step 1 fails like step 2, the transport close is
ruled out; the remaining difference with pyEzvizApi is the login connection kept open,
which needs a separate decision (not the SDK's behaviour). Then stop: at most three
session runs, never two within 5 minutes.

### 7.x Physical outcome (2026-11-27 evening, read-only, coordinating session)

On a C90 with no other traffic, with the code at 422dbf4, `--close reset` and, five minutes
later, `--close fin` both gave login and time GET status 1 at 10 and 60 s (one connection per
request, no relogin). Correction (2026-11-28): that `--close fin` used the module's
`SessionTls`, which at 422dbf4 already resets, so only the probe closed with FIN and both runs
closed the session connections with a reset. The reset close is verified on this C90; a FIN
close of the session is untested, so the single-worker hypothesis is neither confirmed nor
ruled out. The reset close stays because it is what the SDK does. The earlier failure on another C90 was
taken with three live views open and is recorded as inconclusive
(`docs/pyezvizapi-physical-audit-2026-11-27.json`, `session_tls_native`).
