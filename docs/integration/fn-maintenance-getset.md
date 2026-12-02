<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Maintenance GET/SET identifiers left by the bulk codec (HCNetSDK V6.1.9.4)

Status on 2026-11-28: 30 of the 32 maintenance-family GET/SET identifiers that the bulk codec
(`docs/integration/bulk-config.md`, `docs/coverage/bulk_config.json`) left `not_done` after
its sixth pass (GET_IPV6_LIST and GET_WIFI_CLIENT_LIST_INFO are compared as long connections in `docs/coverage/bulk_remote.json`). Per-name status: `docs/coverage/fn_maintenance_getset.json` (the inventory
merge keeps the stronger status of the two coverage files). **Loopback bench only, synthetic
data, no camera contacted**; production does not use these modules.

## Files

| File | Content |
| --- | --- |
| `camera_native_fn_getset.py` | `read` / `write` / `sdk_view` / `wire_body` for the compared rows, `read_xml_typed` (value-table STD request), `dev_login_ret_info`; the extra conversion kinds below |
| `camera_native_fn_getset_layouts.py` | GENERATED (`tools/fn_getset_capture.py generate`): verified rows only |
| `tools/fn_getset_capture.py` | owner-run capture: bulk survey (reused read-only), repair of the cells it could not explain, checks, generate |
| `test_fn_getset_sdk_fixtures.json` | SDK digests of every check input, the SDK request of each row, measured tables |
| `test_native_fn_getset.py` | rebuilds the check inputs from their labels and compares the native output with the digests |

## Method

For each identifier the bulk capture of `tools/bulk_config_capture.py` runs first in its own
child process (`one`, reused read-only): request form, reply length, index-pattern view or
serialization. A second child of `tools/fn_getset_capture.py` then measures what that row did
not explain and checks the result against the SDK:

- **Cell repair (GET and SET)**: the cells where the learned map differs from the SDK on
  random inputs; for each, the source bytes that change it (every input byte flipped in
  turn). One source: a constant XOR when it is the same on four random inputs (XOR 0 = plain
  copy), else a 256-entry table from a value sweep. SET words where several source bytes meet
  are measured by impulses (every source byte set alone to 1 on the zero structure): a word
  whose impulses are single bits is `word |= byte << k`, kept only when it also matches four
  random structures.
- **Strings**: runs of unexplained cells next to a string or copy field, and copy fields that
  differ, are re-tried as one NUL-terminated field (copy up to the first NUL, zeros after).
- **Checks**: eight random inputs, all-0xFF (and zero for SETs), random inputs with a NUL in
  every string field; SETs on the device path also with random conditions; per-identifier
  inputs where a table or a mode decides (device-type names, every mode value). A row is
  generated only when every check is equal byte for byte, no cell is left unexplained, and
  the native request equals the SDK's (command, family, size, header bytes 30:32, tail).

## What was found

- **User names and passwords travel XOR-ed with the constant cycle 73 8B 55 44** (GET views,
  SET tails, the condition of USER_RIGHT_CFG). The key is the same for every login value tried
  (challenge, session id, seed, user name, password): an obfuscation, not a session cipher.
- **Rights bitmaps** (SET_USERCFG, SET_USERCFG_EX): BE32 words built as
  `word |= dwRight[k] << k` over the local and remote right DWORDs (all four bytes of each).
- **GET_DEVICECFG_V50**: when the first wire byte of the model field is 0 the SDK writes the
  name of the device type (wire byte 123) from a 256-entry table (DVR, ATMDVR, ..., IPCAM,
  "UNKNOWN TYPE"); type 0 keeps the plain copy.
- **GET_STREAM_DST_COMPRESSIONINFO**: one cell through a measured 256-entry table.
- **GET_CERT**: 64-byte NUL-terminated string fields that the bulk learner had split.
- **SET_OPERATION_TIME_CFG**: a union chosen by the mode byte 4: modes 1, 4, 5, 6 serialize two
  DWORDs, mode 2 three, mode 3 four, every other value none (`switch` kind).
- **GET_CLOUD_URL**: GetSTDConfig in XML mode; condition byte 4 selects the URL name
  (1 OneDrive, 2 GoogleDrive, 3 DropBox; every other value -> 17 locally); reply XML copied
  unchanged after the 12-byte descriptor; status 13 -> 23.
- **GET_DEV_LOGIN_RET_INFO**: answered locally, no request: NET_DVR_DEVICEINFO_V40 (344 bytes)
  equal to `camera_native_session_api.device_info_v40` of the login reply, any channel;
  dwOutBufferSize 0 -> 17, any other size writes all 344 bytes (callers of the SDK must pass
  344); lpBytesReturned untouched.
- **SET_EZVIZ_ACCESS_CFG**: the bulk capture now verifies it; the checks here confirm it.

```python
import camera_native_fn_getset as getset
abi = getset.read(session, 1006, 0, _allow_secret_bytes=True)          # GET_USERCFG_V30
getset.write(session, 125, 0, abi_v1, _allow_write=True, _allow_secret_bytes=True)  # SET_USERCFG
xml = getset.read_xml_typed(session, 6506, 1)                          # GET_CLOUD_URL, OneDrive
info = getset.dev_login_ret_info(login_reply_body)                     # GET_DEV_LOGIN_RET_INFO
```

The private keywords are checked before any other argument; one request on a fresh
connection, never retried; only a status-1 payload-free ACK is accepted for a write; reply
shapes other than the measured one fail closed.

## Round 11 ter bis (2026-12-01): the open rows marked exhausted, with proof

Six of the seven open rows stay `not_done`. Their blockers now say "EXHAUSTED AT THE BENCH",
with the measurement behind it. CLOUDSTORAGE_CFG is compared "without data" (below).
- **USERCFG_V52 and SINGLE_SECURITY_QUESTION_CFG, GET and SET.**
  - Guard page: the input (SET structure, GET / SET condition) ends at a PAGE_NOACCESS page,
    with 0 or 4 bytes readable, at declared sizes 4..1 MiB.
  - Get/SetDVRConfig and Get/SetDeviceConfig answer 17 at once: no fault, nothing sent. The
    refusal comes before the SDK reads any input.
  - Device types, one fresh login each, always 17:
    - login reply bytes 52 (byDVRType) and 51, 0..255;
    - wDevType on every value 0..1,023;
    - each high byte with low bytes 0/1/2/3/0x30/0x80/0xFF;
    - the first 200 values of six equal ranges.
  - Every login bit was already done in round 10.
- **SECURITY_CFG and FUZZY_UPGRADE.**
  - I took the last length answered 6 and the first answered 43: 260 / 261 bytes and 364 / 365
    bytes.
  - At those lengths, every byte of a zero body was set alone to every value 1..255: 132,855
    and 185,895 replies.
  - The outcome never changed. The SDK decides 6 / 43 on the reply length alone, and no length
    of this one-frame reply is accepted.
- **CLOUDSTORAGE_CFG: compared "without data"** (owner decision 2026-12-01, as GET_ALARM_INFO).
  - With the output filled with 0xEE, every accepted reply makes the SDK write the 508 bytes,
    **always all zero: no field is mapped**. The reply content is never copied.
  - Accepted reply: frame status 1 and 0..392 bytes, whatever it holds (zero, random, all
    0x01, the request tail echoed, a size word first, two frames). From 393 bytes: 43.
  - Every other status tried (71: 0, 2..64, 100, 255, 256, 1000..1002, 65536) ends with the
    SDK error measured for it, the same with
    an empty, 16- or 256-byte body. 39 and 100 give FALSE with error 0.
  - Native (`zero_view` in `camera_native_fn_getset_layouts`, hook `ZERO_GETS` of the capture
    tool): the same zero structure for the accepted lengths, the measured error for every
    other status, anything else refused. Behind `_allow_secret_bytes` (name rule). Checked on 18
    replies, the length edges and the whole status table (`test_native_fn_getset.ZeroViews`).
  - **A real device may answer in another form, which the bench did not find.**

## Round 11 ter (2026-12-01)

- **SET_IPADDR_FILTERCFG_V50 compared** (`GUARDED_SETS`).
  - SetDeviceConfig accepts any dwInParamBufferSize and serializes bytes past a small buffer. The
    bulk survey's 4-byte structure therefore made the learned map read stray memory.
  - The structure (dwSize = its size) is placed right before a PAGE_NOACCESS page. The smallest
    size that does not fault and sends one request is what the SDK reads: 1,048 bytes, with a
    4-byte condition, request 1,084 bytes. Technique of `device_read_extent` in
    `tools/bulk_config_capture.py` (GET/SET session), reimplemented in this tool.
  - Learned on condition + structure: no validated byte.
  - Checks: 12 inputs equal, 6 logins equal.
- **GET_IPADDR_FILTERCFG_V50 compared** (`HOLE_GETS`).
  - GetDeviceConfig with an empty condition and a 1,048-byte reply (u32 size word) writes the
    1,048-byte structure except bytes 6..23. Those 18 bytes are never written, the same ones with
    zero and random replies, measured with two output fills.
  - The bulk survey called that "unwritten holes" and stopped. The view is learned and compared on
    a zeroed output buffer, so those bytes read 0, as in a caller's zero-initialised buffer.
  - Checks: 11 bodies equal.
- **GET_USER_RIGHT_CFG compared (adopted)**. The bulk_config session verified it in its round 19
  (`xor_fields` in `tools/bulk_config_capture.py`).
  - Condition: BE32 1, then the 80-byte condition, whose user-name field goes on the wire XOR-ed
    with 73 8B 55 44. The request tail was equal on 3 conditions.
  - The accepted reply is 156 bytes with a `u16m4` size word. The view gives the 152-byte
    structure: byte 0 = 152, bytes 1..3 zero, bytes 4..23 copied from reply offset 4, zeros after. It was equal on
    3 random bodies and on all-0xFF.
  - The adoption is in the tool's code: `ADOPTED` lists the name, and `adopt()` turns the bulk
    tool's verified row into a `get_view` journal entry. `capture` keeps an adopted entry (also
    with `--redo`). It rebuilds a lost one from the bulk tool's row, which must come back
    verified (else exit 5). `generate` refuses a journal whose adopted entry lost its mark
    (exit 5, nothing written). Its check
    bodies are the bulk tool's (`get_check_inputs`, seeds 1..3 and `ones`), because the SDK
    digests were taken on those. `GetShape` carries `inputs: 'bulk'` so the tests rebuild the
    same bodies.
  - The request rebuilt by this codec (`xor` segment of the condition) equals the captured one.
- SET_USERCFG, SET_USERCFG_EX and SET_PRIVILEGE_PASSWORD were already compared here, with the
  same XOR conversion. They stay `not_done` only in the bulk codec's own coverage.

## Round 10 (2026-11-30)

Nothing new compared; the open rows stay `not_done` with these measurements added to their
blockers:
- **SECURITY_CFG**: at 252..260 bytes, 256 random seeds and 32 typed bodies per length (levels 0..3,
  flags 0/1, BE32/LE32 small values) with five size words, both as the reply to 0x2000b and to
  the 0x113043 fallback: always 6. No body passed, so there was nothing to bisect.
- **FUZZY_UPGRADE**: the same at 360..364 bytes: always 6.
- **CLOUDSTORAGE_CFG / USER_RIGHT_CFG**: dwOutBufferSize 4..2,048 with replies of the same length
  (and +4): 17 for every size except 508 / 152, where those lengths give 43 / 6.
- **The reply header words 2 and 4** (always 1 and 0 so far) varied on all four: no change.
- **USERCFG_V52 / SINGLE_SECURITY_QUESTION_CFG**: every bit of the second login reply
  (bytes 4..251) flipped alone: always 17, nothing sent.
- **Get/SetAlarmSubscribe** (functions file): byte 100 bit 5 of the login reply makes
  SetupAlarmChan_V41 arm with 0x111021 instead of 0x111020; the subscribe request then follows on
  that connection, and nine reply forms still leave the SDK waiting.

## Round 9 bis (2026-11-30)

`fn_maintenance_getset.json`: 20 sdk_compared / 10 not_done of 30 (before: 13 / 17).

- **GET_USERCFG_V40 / V50 / V51 compared.** The single-bit study (every bit of wire user 0, then
  samples of users 1, 15 and 31, each set alone on the zero body) gave the element layout,
  written out in `user_list_view` of `tools/fn_getset_capture.py`. The 7,812-byte V30 reply (32
  users of 244 bytes) becomes dwSize, dwMaxUserNum 0, and 32 elements of 16,768 bytes (V51:
  19,760, plus 256 trailing zero bytes). Each element holds:
  - name and password, XOR 73 8B 55 44;
  - the 32 rights flags of GET_USERCFG_V30;
  - eight channel bitmaps (only the first 8 of their 16 bytes are read) turned into 512-entry
    LE32 lists of channel numbers, ascending, then 0xFFFFFFFF (`clist`); V51 has a ninth list,
    left zero;
  - the IPv4 address as text, octets reversed;
  - the IPv6 address as text, in the SDK's own form (`v6sdk`, `ipv6_text`), which differs from
    Python's `ipaddress`: `::a.b.c.d` only when word 6 is nonzero, `::ffff:a.b.c.d` always, no
    ISATAP or `::ffff:0:` forms; measured on 352 addresses;
  - 10 copied bytes and 32 flags from a BE32 word.

  V50 writes 536,840 in dwSize but only 536,584 bytes. Checks: the single-bit bodies, random,
  sparse (80% zero) and all-0xFF bodies, and 64 IPv6 edge addresses.
- **Login gate**: bit 7 of byte 78 of the second login reply set -> the SDK refuses V40/V50
  locally with 17 (nothing sent) and sends 0x110032 for V51 (not measured, refused here). Found
  by bisection over the complement login, then a 256-value sweep. Compared under six logins.
- **SET_USERCFG_V30 / V40 / V50 / V51 compared as the inverse of the verified GET view**
  (`invert_view`): SetDVRConfig of the structures the GET produces sends 0x110031 with the wire
  body the view reads, the bytes the view ignores at zero, on channels 1 and 2. Structures no
  GET produces are refused natively, because they were never compared.
- **Duplicate user names -> SDK error 79, nothing sent** (SET_USERCFG, SET_USERCFG_EX and the
  SETs above; `check_unique_names`):
  - names are compared as C strings that run on into the password;
  - empty names never clash, and case matters;
  - equal 48-byte name + password fields without a NUL were not modelled (the SDK compares
    further, with results that depend on the structure) and are refused natively.

  Before this round the native SET_USERCFG / SET_USERCFG_EX sent such structures.
- **Bit 7 of login byte 86 set -> the SDK sends a transformed SET tail** (same command and size,
  every byte different) for SET_USERCFG, SET_USERCFG_EX, SET_EZVIZ_ACCESS_CFG,
  SET_PRIVILEGE_PASSWORD and the user SETs above. That form was not measured, so these SETs are
  refused natively under such a login (`login_gates`). SET_USER_RIGHT_CFG and
  SET_OPERATION_TIME_CFG are unaffected, and so are the GETs (plain replies give the same
  output). Before this round the native SETs ignored the login. The same bit changes 21 SETs of
  the bulk codec (reported, not changed here).
- **GET_USERCFG_V30**: its IPv6 fields now use `v6sdk` (the bulk `v6` gave Python's text for
  `::a.b.c.d` addresses); checked on the same sparse and IPv6 edge bodies.
- **The GET_PLAYPLAN_TEMPLATE lever (dwOutBufferSize 1 MiB, eight random seeds per length)
  changed nothing** for SECURITY_CFG (6 up to 260 bytes, 43 from 261), FUZZY_UPGRADE (6 below
  365, 43 from 365), CLOUDSTORAGE_CFG and USER_RIGHT_CFG (both need their exact output size:
  larger -> 17; random seeds: the structure stays zero / 156 bytes -> FALSE with error 0),
  USERCFG_V52 and SINGLE_SECURITY_QUESTION_CFG (17 with every size, nothing sent).

## Round 9 (2026-11-30)

- **GET_CURRENT_VALID_PORT** compared (`read_valid_port`): GetDVRConfig sends 0x110000 (the
  NETCFG_V30 request) and then 0x11610d, both without a tail. The first reply's content is ignored
  (4..492 bytes; 0 or 1 byte -> 6, more -> 43); the second reply is accepted at 12..1,112 bytes when
  its BE32 at offset 8 is 3 (found with plausible small-value bodies, then every value of that
  word swept); the SDK writes 6 bytes, 80 00 00 00 and the LE16 of the reply's BE16 at 6, for any
  dwOutBufferSize >= 1. Statuses 13/0/2 and a closed connection -> 23/9/2/9 on both replies.
- Plausible-content replies (0x01, BE32 1, BE16 8000, small random values) changed nothing for
  SECURITY_CFG, FUZZY_UPGRADE and CLOUDSTORAGE_CFG (blockers updated).

## Round 8 (2026-11-28): corrections from the physical read-only check

- **GET_DEVICECFG_V50** (C90): the 180-byte reply was equal on both paths, the 500-byte structure
  differed at 138-139, 165, 169 and 236. Replaying the camera body on the bench: 136..139 is a
  date word (wire BE32 at 104, year/month/day) whose year the SDK widens: 2000 is added to the
  BE16 year when it is below 100 (`year100`, threshold measured with every value 0..300); 165,
  169 and 236 do not come from the reply but from bytes 63, 64 and 65 of the second login reply
  (three logins with different bodies), so `sdk_view` now takes `login_info` and `read` passes
  `session.login_info`. Checked on a camera-shaped body (the C90 reply with name, serial number
  and model replaced by synthetic text) under three logins.
- **SET_USERCFG_V30**: the SDK answers at once with the 25,348-byte structure; request and rights
  words are reproduced, the user name/password fields not yet (2,048 cells): still not_done.
- **GET_USERCFG_V40/V50/V51**: the bulk `bitmap_lists` detector finds 32 lists, the view still
  differs on about 57,000 cells: still not_done.
- On the ISAPI login mode the refused identifiers answer 17 or 23 without any HTTP request.
- `tools/fn_getset_capture.py`: exit status 3 when the bench login is refused, 4 (with the list)
  when the journal is incomplete; `generate` writes its three files to temporary files first and
  replaces them only when all three are written; GET_IPV6_LIST and GET_WIFI_CLIENT_LIST_INFO are
  compared in `bulk_remote.json` and are no longer targets here (a test flags any own not_done
  entry compared elsewhere).

## What stays not_done and why

See the blockers in `docs/coverage/fn_maintenance_getset.json`: user V52 and security
questions (every shape refused), SECURITY_CFG / FUZZY_UPGRADE (reply content validated beyond
every scan, also with a 1 MiB output and random seeds), CLOUDSTORAGE_CFG (reply never reaches
the structure). USER_RIGHT_CFG GET has been compared since round 11 ter (adopted, see above).
Since round 11 ter bis the six still open are marked exhausted at the bench, each with its
proof, and CLOUDSTORAGE_CFG is compared "without data".

## Re-running

```
python tools/fn_getset_capture.py capture --sdk-dir <SDK copy outside the repo> --journal <dir outside the repo> --jobs 3
python tools/fn_getset_capture.py generate --journal <same dir>
python -W ignore -m unittest test_native_fn_getset
```
