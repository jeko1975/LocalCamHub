<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# pyEzvizApi ideas: local PTZ frame, short ACKs, header-only rejections

State on 2026-11-27: **compared with the original HCNetSDK V6.1.9.4 on the loopback
bench only.** No camera was contacted, nothing moved, the DLL is never loaded by the
runtime modules or the tests. Nothing here is reachable from production routes or
workers. Per-name statuses: `docs/coverage/pyezvizapi_ptz_ack.json`.

| File | Content |
| --- | --- |
| `tools/pyezvizapi_ptz_ack_capture.py` | bench capture (synthetic login, no relay option) |
| `test_pyezvizapi_ptz_ack_fixtures.json` | its output: PTZ requests, 21 reply shapes x 4 calls, status sweep x 3 commands |
| `camera_native_header_reply.py` | new private helper: `read_reply` (keeps the size word), `classify`, `sdk_outcome`, `SDK_ERRORS` |
| `test_native_header_reply.py` | fixture comparisons (14 tests, no SDK, no network) |

Re-run: `python tools/pyezvizapi_ptz_ack_capture.py --sdk-dir <SDK folder outside the repo>`
then `python -W ignore -m unittest test_native_header_reply`.

## What was taken from where

Ideas only; no pyEzvizApi code was copied (no NOTICE change needed). The four tails of
PR #457 are used as test vectors (wire facts quoted in the PR text).

| Idea | pyEzvizApi source | Our module | Bench evidence |
| --- | --- | --- | --- |
| Local PTZ = 0x30203, tail BE32 channel / signed command (stop = -(command+1)) / speed, ACK (16, 1, 1, 0) | PR #457, merge `f24b74191a4bfcfc7e92c09c29abe8703f53dee5` (`hcnetsdk/configuration.py` `hcnetsdk_ptz_control_command_port_body_tail`, `cli/commands/lan.py` `_ptz_acknowledged`) | `camera_native_ptz.move_payload` (unchanged: already equal) | SDK sends the same 4 tails + up/down; family 0x63000000, size 44, no channel at 30:32 |
| Bounded start/stop: start never retried, stop retried once, stop always sent | same PR, `cli/commands/lan.py` `_handle_ptz` | `camera_native_ptz.PTZ.pulse` (unchanged: same rules already) | - |
| Short ACK refused where a full header is required (`allow_short_ack=False`) | PR #304, commit `a72e4be2da8985a918c27c8fc24906cfaa63be32` (`pyezvizapi/hcnetsdk.py` `read_hcnetsdk_tcp_frame`) | `camera_native_header_reply.read_reply` / `classify` | size word 0/8/15 + status 1 -> SDK error 43 for 0x30203, 0x11000, 0x110040 |
| Header-only rejection kept as a raw code (`capabilities_error`) instead of "no capabilities" | PR #304, merge `22ddb9088c5b74f84f912b1fcfdedb1921c1fae3` (`discover_hcnetsdk_stream_details`) | `classify()['device_status']`; proposed `AbilityError.device_status` | status table identical for the 3 commands; second word ignored by the SDK |
| servicesSwitch PUT succeeds only with `statusCode == 1` | `hcnetsdk/configuration.py@57be4a4f` `ezviz_lan_services_switch_succeeded` | `camera_native_ezviz_isapi.put_services_switch` (unchanged: same rule) | not re-measured (write, never run) |
| GET1040 offsets 4/32/60/88 | `hcnetsdk/constants.py@57be4a4f` `HCNETSDK_COMPRESSION_CFG_*_OFFSET` | `camera_native_compresscfg_v30.BASES` (unchanged: equal) | header-only ACK without body -> SDK error 6 |

## Findings

1. **PTZ frame: no difference.** pyEzvizApi's frame for `NET_DVR_PTZControlWithSpeed_Other`
   is byte for byte ours (`~cmd == -(cmd+1)`) and the SDK's on the bench; their frame
   wrapper (`hcnetsdk_command_port_control_frame`, zero MAC mask) is our
   `camera_native.Session.command`. The camera ACK they saw, `(16, 1, 1, 0)`, is the
   bench ACK. So no new serializer candidate was added.
2. **The October stop refusal is a camera answer, not a form problem.** The first camera
   answered the stop (0x30200 and 0x30203) with second word 0xe and status 14; the SDK
   itself got error 11. On the bench status 14 maps to error 11 for every command, so
   SDK and native received the same refusal. What pyEzvizApi did differently on its C6N:
   the stop was sent **while a start was running** (start ACKed, 0.5 s, stop), and every
   command used a **fresh login** (login socket closed, control on a new socket within a
   second). Two plausible explanations, neither verifiable without motion: the camera
   refuses a stop when nothing moves, or the first camera is a model that refuses this
   path. Note also that a native `...0001` session is answered 151 on a real C6N about
   5 s after login (`docs/integration/session-lifetime.md`): a PTZ pulse must use a
   fresh session or `SessionV2`, which is what pyEzvizApi's login-per-command does.
3. **The SDK decides on the status word only.** The second header word is ignored
   (0x77 or 151 with status 1 succeed). pyEzvizApi's capability-rejection rule
   "second word == status not in (0, 1)" is stricter; `classify` reports it only as the
   `pyezvizapi_rejection` hint.
4. **Status 151 is not a capability answer.** The SDK logs in again and resends the
   request twice on status 151, 30 or 34 (three sends, then error 151 / 47 / 55), for
   PTZ, ability and GET1040 alike; this matches `camera_native_session_v2.RELOGIN_STATUSES`.
   The 151 pyEzvizApi got from TLS Ability8 is therefore most likely the session
   invalidation the same PR documents, not a capability rejection. Consequence for
   motion: with `SessionV2` relogin enabled, a PTZ start answered 151 is resent, like
   the SDK does (status 151 = not executed); without it the legacy session reports 151.
5. **Short ACKs are a native leniency.** `camera_native.Wire.frame` returns a size-0
   header as an empty frame (correct for the 0x111040 search ACK). The PTZ actuation
   path (`PTZ._exchange`, `ptz_config._send_once`) and `ability_types.get_device_ability`
   therefore accept `(0, 1, 1, 0)` as success, where the SDK fails with 43. A size word
   1..15 already fails natively (invalid header). Fix: proposed diff below.
6. Other measured differences kept as they are (native stricter): a nonzero fourth word
   with status 1 is accepted by the SDK (PTZ and ability); `PtzApi` refuses it, the
   legacy `PTZ._exchange` does not check it (the diff adds the check). A 4-byte payload
   after an ACK: PTZ error 43, GetDeviceAbility success (body copied).
7. Cross-checks, no change: `put_services_switch` uses the same success rule as
   pyEzvizApi (`statusCode == 1`), plus our refusal of `hiksdk: false`. GET1040: same
   record offsets; pyEzvizApi also accepts declared size 0, a longer body cut to the
   declared size and a BE16 size word + 2 zero bytes (`_hcnetsdk_config_declared_size`);
   native keeps the strict 116-byte SDK-measured form (settings-group module, not
   touched). Discovery: pyEzvizApi keeps the login socket open during the two reads
   (newer cameras invalidate the session when it closes); our SessionV2 follows the
   SDK's model instead (login socket closed, timed auth word, relogin on 151).

### Measured status table (header-only, size 16, second word 1, fourth word 0)

Identical for PTZControlWithSpeed_Other (0x30203), GetDeviceAbility (0x11000) and
GetDVRConfig 1040 (0x110040). Status -> NET_DVR_GetLastError:

0->9, 2->2, 3->1, 4->2, 5->13, 6->6, 7->4, 8->15, 9->16, 10->16, 11->20, 12->19, 13->23,
14->11, 15->18, 16->22, 17->14, 18->5, 19->19, 20->20, 21->21, 22->48, 23->49, 24->24,
25->25, 30->47 (relogin), 34->55 (relogin), 99/150/151 (relogin)/152/153/200/1000 -> same value.

## Proposed diff (not applied: files owned by others)

Checked in a scratch copy: with it, the PTZ, ability and header-reply tests and the
whole suite pass unchanged. `camera_native_ptz.py` / `camera_native_ptz_config.py` are
being changed by the main session; `camera_native_ability_types.py` is left to the
coordinator to avoid conflicting edits.

```diff
--- a/camera_native_ptz.py
+++ b/camera_native_ptz.py
@@ -10,6 +10,7 @@
 import struct
 import time
 import camera_native as native
+import camera_native_header_reply as header_reply
 from sd_recordings import RecordingError
 
 MOVE_COMMAND=0x30200
@@ -21,6 +22,12 @@
 CRUISE=frozenset((30,31,32,33,37,38))
 TRACK=frozenset((34,35,36,44,45,46))
 
+class PtzRejected(RecordingError):
+    """Complete header-only rejection with a status measured on the SDK bench (not retried)."""
+    def __init__(self,verdict):
+        super().__init__('Comando movimento rifiutato dalla telecamera (stato %d): rileggere lo stato.'%verdict['device_status'])
+        self.device_status=verdict['device_status'];self.sdk_error=verdict['sdk_error']
+
 def integer(value,low,high):
     if type(value) is not int or not low<=value<=high:raise ValueError('Parametro movimento non valido.')
     return value
@@ -86,10 +93,20 @@
         context=closing(native.Wire(self.device.host,time.monotonic()+2,None,1)) if emergency else self.device.wire()
         with context as wire:
             wire.deadline=min(wire.deadline,time.monotonic()+1)
-            wire.send(packet);family,status,_,reply=wire.frame()
-        valid_padding=not reply or command==POSITION_SET and reply==b'\0'*8
-        if status!=1 or not read and (family!=1 or not valid_padding):raise RecordingError('Comando movimento non confermato: rileggere lo stato.')
-        return reply
+            wire.send(packet)
+            if read:_,status,_,reply=wire.frame()
+            else:answer=header_reply.read_reply(wire)
+        if read:
+            if status!=1:raise RecordingError('Comando movimento non confermato: rileggere lo stato.')
+            return reply
+        # PTZPOS SET: 8 zero bytes after the ACK header were accepted in October (physical).
+        if command==POSITION_SET and (answer.size,answer.word1,answer.status,answer.body)==(24,1,1,b'\0'*8):return answer.body
+        # SDK bench (camera_native_header_reply): ACK exactly (16,1,1,0); size 0/8/15 is error 43
+        # in the SDK; the second word must be 1, the form real cameras send.
+        verdict=header_reply.classify(answer,word1=1)
+        if verdict['class']==header_reply.REJECTED:raise PtzRejected(verdict)
+        if verdict['class']!=header_reply.POSITIVE:raise RecordingError('Comando movimento non confermato: rileggere lo stato.')
+        return answer.body
     def position(self,channel=1):
         return position_state(self._exchange(POSITION_GET,struct.pack('!I',channel_number(channel)),read=True))
     def _actuate(self,payload,*,emergency=False):
--- a/camera_native_ptz_config.py
+++ b/camera_native_ptz_config.py
@@ -31,6 +31,7 @@
 import hashlib
 import struct
 import camera_native as native
+import camera_native_header_reply as header_reply
 import camera_native_ptz as ptz
 import camera_native_ptz_struct as layouts
 from sd_recordings import RecordingError
@@ -261,10 +262,11 @@
     try:
         with device.wire() as wire:
             dispatched = True
-            wire.send(packet); _, status, returned, data = wire.frame()
+            wire.send(packet); answer = header_reply.read_reply(wire)
     except (native.NativeError, OSError):
         return 'uncertain' if dispatched else 'not_sent'
-    return 'accepted' if status == 1 and returned == 0 and not data else 'not_confirmed'
+    # (16, any, 1, 0) without data; a size word below 16 is error 43 in the SDK (bench).
+    return 'accepted' if header_reply.classify(answer)['class'] == header_reply.POSITIVE else 'not_confirmed'
 
 
 def write(device, name, channel, revision, values, *, _allow_write=False, _allow_motion=False):
--- a/camera_native_ability_types.py
+++ b/camera_native_ability_types.py
@@ -27,13 +27,15 @@
 from xml.etree import ElementTree as ET
 import camera_native as native
 import camera_native_ability as ability_v1
+import camera_native_header_reply as header_reply
 
 COMMAND = 0x11000
 FAMILY = ability_v1.SETTINGS_FAMILY
 MAX_INPUT = 64 * 1024
 MAX_REPLY = 1024 ** 2
 BUFFER_TOO_SMALL = 43
-STATUS_ERRORS = {2: 2, 13: 23, 23: 49, 1000: 1000}
+# 0, 14 and 151 from test_pyezvizapi_ptz_ack_fixtures.json (same bench, same command 0x11000).
+STATUS_ERRORS = {0: 9, 2: 2, 13: 23, 14: 11, 23: 49, 151: 151, 1000: 1000}
 BINARY_TYPES = frozenset({0x400, 0x401, 0x402})
 # Public HCNetSDK names of the documented types (wire form measured for all of them).
 ABILITY_TYPES = {
@@ -52,8 +54,10 @@
 
 class AbilityError(native.NativeError):
     """SDK-style failure: ``code`` is the NET_DVR_GetLastError value the SDK reports."""
-    def __init__(self, code):
+    def __init__(self, code, device_status=None):
         super().__init__('Capacità non disponibile (codice %d).' % code); self.code = code; self.sdk_error = code
+        # Raw header-only device status (pyEzvizApi ``capabilities_error`` analogue), if any.
+        self.device_status = device_status
 
 
 class UnmeasuredReply(native.NativeError):
@@ -97,7 +101,7 @@
         raise ValueError('Dimensione del buffer non valida.')
     if status != 1:
         if status in STATUS_ERRORS:
-            raise AbilityError(STATUS_ERRORS[status])
+            raise AbilityError(STATUS_ERRORS[status], status)
         raise UnmeasuredReply('Stato di risposta non misurato.')
     if type(body) is not bytes or len(body) > MAX_REPLY:
         raise UnmeasuredReply('Risposta oltre il limite.')
@@ -135,5 +139,8 @@
         packet = device.command(COMMAND, tail)
         packet = packet[:4] + struct.pack('!I', FAMILY) + packet[8:]
         wire.send(packet)
-        _, status, returned, body = wire.frame()
-    return output(status, returned, body, out_size)
+        answer = header_reply.read_reply(wire, MAX_REPLY)
+    if answer.size < header_reply.HEADER and answer.status == 1:
+        # Measured: a size word below 16 with status 1 is error 43 (other statuses: their error).
+        raise AbilityError(header_reply.SHORT_ACK_ERROR, answer.status)
+    return output(answer.status, answer.returned, answer.body, out_size)
```

Status 17 (SDK error 14) and the other swept statuses are left out of the ability diff
on purpose: `test_native_ability_types` asserts that 17 is unmeasured for 0x11000; it
now is measured, so the coordinator may extend `STATUS_ERRORS` to the full table above
together with that test.

## Read-only physical procedures (coordinator only, no motion, no writes)

One camera at a time; never `c6n-a`; never `plate-a` between
16:55 and 17:40. Record header words only (size, second word, status, fourth word),
never bodies with personal data, never credentials.

1. **Rejection header shape (validates finding 3).** With a fresh native session, send
   one read the camera is known to refuse (e.g. `NET_DVR_GET_CRUISE`, 0x1100e0, refused
   by C6N/H8c/C90 on 2026-11-27) and record the four header words. Expected from the
   October PTZ answer: second word == status. If it holds on all three models the
   pyEzvizApi hint is a camera habit, still not an SDK rule.
2. **Ability on an expired session (validates finding 4).** Native `...0001` session,
   wait 8 s after login, then `GetDeviceAbility` type 8 with the AudioVideoCompressInfo
   input: expected header `(16, 151, 151, 0)` or `(16, x, 151, 0)`. Repeat with a fresh
   session (< 2 s): expected the XML. This separates "session invalid" from "ability
   refused".
3. **GET1040 header-only answers.** Same session as 2 within 2 s: `GET_COMPRESSCFG_V30`
   channel 1; record the size word and status to confirm that the camera never uses a
   short (< 16) or header-only form for a supported GET.
4. **Not part of the read-only plan:** any PTZ start or stop (even a stop alone is a
   control command). If the owner later allows motion, the comparison to run is
   pyEzvizApi's: fresh session, start `(1, 23, 0, 4)` on 0x30203, 0.2 s, stop
   `(1, 23, 1, 4)`, record both reply headers; then a stop alone, to test whether the
   status-14 refusal means "nothing to stop".

## Applied 2026-11-27 (branch correzioni-pyezviz)

`PtzRejected` (measured header-only refusal with `device_status`/`sdk_error`),
`_send_once` through `camera_native.read_ack` (classifier of this module), the
`ability_types` table (all swept statuses, 17 -> 14 with its test), `device_status` and
the short ACK as error 43. Not applied: accepting only (16, 1, 1, 0). The coordinator's
bench rule wins: the SDK ignores the second word and accepts fourth word 5, so
`PTZ._exchange` and `PtzApi` accept (16, any, 1, 0|5).
