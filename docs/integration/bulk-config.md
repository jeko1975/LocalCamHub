# Remaining GET/SET configuration identifiers: bulk native codec (HCNetSDK V6.1.9.4)

Scope: every `configuration_commands` entry of `docs/sdk-api-inventory.json` whose
`coverage` was `not_done` on 2026-11-27, all families except `ptz` (handled by another
change). Per-name status: `docs/coverage/bulk_config.json`.

Nothing here is used by production: no HTTP route, worker or `camera_control` path
imports these modules (a test checks it). They never load the vendor DLL.
**No physical verification and no camera contacted**: every request below was sent only
to loopback fake peers, with synthetic data.

## Modules

| File | Content |
| --- | --- |
| `camera_native_bulk_config.py` | generic codec: request forms, reply views, SET serializations for the `dvr` and `device` paths, XML mode of the `std` path (`read`, `write`, `read_xml`, `write_xml`, `sdk_view`, `wire_body`, `request`, `std_request`) |
| `camera_native_bulk_config_layouts.py` | GENERATED layouts (`tools/bulk_config_capture.py generate`): only rows verified against the SDK |
| `tools/bulk_config_capture.py` | owner-run black-box capture against the original SDK on a loopback fake peer (`capture`, `generate`) |
| `tools/bulk_config_refine.py` | second-pass learners of value-dependent conversions (bits, IP text, strings, tables, floats) |
| `tools/bulk_config_std_struct.py` | STD structure mode (byDataType 0) SET capture: structure size, request template, structure -> XML map |
| `test_bulk_config_capture_tool.py` | capture-tool safety: login refusal exits nonzero, `--sdk-log-dir` forwarded, no partial generate |
| `test_bulk_config_sdk_fixtures.json` | compact fixture: request forms, sizes, sha256 of every SDK output, layout digests |
| `test_native_bulk_config.py` | comparisons without the DLL, policy gates, loopback reads/writes |
| `camera_native_bulk_remote.py` | long-connection GETs (`NET_DVR_StartRemoteConfig`): start request, block reader, item -> SDK structure (`read_list`) |
| `camera_native_bulk_remote_layouts.py` | GENERATED (`tools/bulk_remote_capture.py generate`): verified long-connection rows only |
| `tools/bulk_remote_capture.py` | owner-run black-box capture of the long-connection protocol and of each identifier |
| `test_bulk_remote_sdk_fixtures.json` / `test_native_bulk_remote.py` | fixture and tests of the long-connection rows (no DLL) |

The runtime module is self-contained (its own errors, single-send helpers and a copy of
the measured segment semantics); only the capture tool reuses
`tools/maintenance_sdk_capture.py` helpers read-only. No existing per-family module was
changed.

## Method

`tools/bulk_config_capture.py capture --sdk-dir <SDK copy> --journal <folder outside the repo>`
logs the original SDK in to the `tools/sdk_oracle.py` fake device on 127.0.0.1 (synthetic
login, relay refused) in **one child process per identifier**, so that an SDK crash costs
only that identifier and is recorded (`sdk_crashed`). Rows go to the journal one file per
identifier (re-runs skip finished ones); `generate` builds the layouts, the fixture and the
coverage file from the journal.

For each identifier the capture looks for a call shape that makes the SDK send a request:

1. **`dvr`**: `NET_DVR_GetDVRConfig` (channel 1 and 2 against a bare ACK; when the SDK
   falls back to a second command after the ACK the first one is mapped and the fallback
   recorded) / `NET_DVR_SetDVRConfig` with the structure size measured by
   `tools/config_sdk_capture.py` (first dwSize not refused with error 17) or the SDK view
   size of the verified GET.
2. **`device`**: `NET_DVR_GetDeviceConfig` with dwCount 0xFFFFFFFF and no condition, then
   dwCount 1 with a condition buffer of 0..2048 bytes (step 4) whose first DWORD is its
   size and whose second DWORD is the channel; `NET_DVR_SetDeviceConfig` with the paired
   GET's condition and structure size (or a parameter dwSize scan 4..8192).
3. **`std`**: `NET_DVR_GetSTDConfig` / `NET_DVR_SetSTDConfig` with `NET_DVR_STD_CONFIG`
   (public layout: lpCondBuffer/dwCondSize/lpInBuffer/dwInSize/lpOutBuffer/dwOutSize/
   lpStatusBuffer/dwStatusSize/lpXmlBuffer/dwXmlSize/byDataType/byRes[23]), condition
   0..1024 bytes; SETs first in XML mode (byDataType 1).

Then, per path:

- **Request form**: wire command, family word, channel placement (none, BE16 at header
  bytes 30:32, BE32 tail prefix, or both; for `device` the whole condition structure is
  learned as a byte map to the tail and checked on random conditions).
- **Reply length** (`dvr`, `device`): first the sizes measured earlier by
  `tools/config_sdk_capture.py`, then the error 6 / error 43 boundary (binary search) and
  the eight lengths below it with every size word (none, BE32 length, BE16 length, BE32
  length-4), then a linear scan (step 4 up to 8 KiB). A reply accepted at 63 KiB is a
  variable-length list and is not mapped. For `device` the minimal accepted output buffer
  gives the structure size.
- **GET view**: which wire byte lands in each structure byte, from two index patterns and
  a random one (copies in both byte orders, constants, zero-means-default rules, IPv4/IPv6
  text), plus, measured here for the first time: single-precision floats equal to a BE16
  or BE32 wire value divided by 10^n (VCA points and regions), and bytes holding one wire
  bit (bit-index patterns, 2 x log2(bits) extra calls). Checked on three random bodies and
  an all-0xFF body.
- **SET serialization**: the same from structure to wire, plus floats multiplied by 10^n
  in single precision then rounded or truncated (decided per field by the checks), and
  bit fields (`word |= byte << n` into a BE32/BE16 word, or one bit per nonzero byte).
  Checked on the SDK's own view of verified GET replies, three random structures, all-0xFF,
  dotted-IPv4 text at every 4-aligned offset (two alignments), IPv6 text, and valid floats
  when float fields exist. Inputs outside the compared domain (NaN, out-of-range floats)
  are refused by the native serializer instead of being guessed.
- **STD XML mode** (`byDataType` 1): the request line template (`{channel}` checked with
  channels 1, 2 and 13), the tunnel block form (identical to `NET_DVR_STDXMLConfig`), that
  lpXmlBuffer is sent unchanged as the PUT body, and that the reply XML after the 12-byte
  descriptor is copied unchanged into lpXmlBuffer; status-13 replies give SDK error 23.

Only rows whose every check matched byte for byte are generated. Compared fields: tail,
size, command word, family word and header bytes 30:32. Header bytes 24:30 (the SDK sends
the client MAC) and the auth word are deliberately not compared (see `tools/sdk_oracle.py`).

## Functions to call

```python
import camera_native_bulk_config as bulk

bulk.read(session, number, channel=1)                       # SDK structure bytes (raw, offset-based)
bulk.read(session, number, 1, _allow_secret_bytes=True)      # users, keys, Wi-Fi, accounts, servers...
bulk.read(session, number, 1, cond=condition_bytes)          # device path, explicit condition
bulk.write(session, number, 1, abi, _allow_write=True)       # + _allow_secret_bytes=True when secret-bearing
bulk.read_xml(session, number, 1)                            # STD identifiers, XML mode
bulk.write_xml(session, number, 1, xml_bytes, _allow_write=True)
bulk.write_struct(session, number, 1, abi, _allow_write=True)  # STD structure mode, measured flat documents
bulk.write_struct(session, 6697, 1, abi, _allow_write=True, _allow_motion=True)  # PTZ identifiers
```

`status13_error` / `status2_error` in the STD layouts are the SDK errors SetSTDConfig
(GetSTDConfig for 13) returned on the bench when the device answered an empty reply with
status 13 (23 for every row) or status 2 (2 for every SET row). `read_xml` and
`write_xml` raise `BulkConfigError` with that `sdk_error` and `outcome='acknowledged'`
(the device refused: not an uncertain outcome); any other non-1 status stays
`CommandUncertain` for writes, because it was not measured.

For device-path GETs found by the exact-size scan the condition layout is the SDK's, not
necessarily "dwSize, channel": pass the condition bytes explicitly (`cond=`) when the
channel is not at offset 4 (e.g. `NET_DVR_STREAM_INFO`-sized 72-byte conditions).

Rules: the private keywords are checked before any other argument; exactly one request on
a fresh connection, never retried; only a status-1, payload-free ACK is accepted for a
write (anything else raises `CommandUncertain`: re-read before retrying); reply shapes
other than the measured one fail closed.

## Result after the twenty-first pass (2026-12-01, 869 identifiers)

803 identifiers of the first capture plus the five PTZ leftovers, plus (eighth pass) 61 priority-1
identifiers that other modules implemented without an SDK comparison. `sdk_compared` = every
captured request rebuilt byte for byte by the native builder (a generate-time cross-check
demotes any row that fails, structure-mode rows included) and every reply view /
serialization / XML equal to the SDK on all synthetic inputs. `xml` = STD rows compared in
XML mode (byDataType 1); `struct` = SetSTDConfig structure mode (byDataType 0) also
compared (the strongest evidence is kept per name).

| Family | Total | sdk_compared | dvr GET | dvr SET | device GET | device SET | xml GET | xml SET | struct | not_done |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `vca_analytics` | 198 | 178 | 20 | 21 | 6 | 9 | 74 | 48 | 6 | 20 |
| `other_device` | 185 | 165 | 42 | 39 | 6 | 3 | 59 | 16 | 9 | 20 |
| `maintenance` | 124 | 98 | 32 | 31 | 3 | 6 | 18 | 7 | 0 | 26 |
| `config` | 122 | 110 | 12 | 53 | 7 | 5 | 21 | 12 | 8 | 12 |
| `alarm` | 64 | 58 | 16 | 17 | 2 | 2 | 13 | 6 | 1 | 6 |
| `face_db` | 48 | 42 | 2 | 2 | 1 | 0 | 21 | 16 | 0 | 6 |
| `preview` | 41 | 36 | 7 | 9 | 5 | 2 | 8 | 3 | 2 | 5 |
| `playback` | 40 | 36 | 11 | 10 | 3 | 1 | 8 | 3 | 2 | 4 |
| `audio` | 28 | 28 | 8 | 10 | 1 | 1 | 5 | 3 | 2 | 0 |
| `ptz` | 13 | 12 | 1 | 0 | 0 | 0 | 8 | 3 | 2 | 1 |
| `serial` | 6 | 5 | 3 | 2 | 0 | 0 | 0 | 0 | 0 | 1 |
| **Total** | 869 | 768 | 154 | 194 | 34 | 29 | 235 | 117 | 32 | 101 |

(The path columns count journal rows. Two `preview` rows are compared by another module and counted only in `sdk_compared`: SET_START_VIDEOAUDIO and GET_STREAM_ATTACHINFO_CFG, `camera_native_stream_cfg`, merged from a3eace4. One `maintenance` row likewise: GET_CLOUDSTORAGE_CFG, `camera_native_fn_getset`, compared "without data".)

First capture: 525 `sdk_compared`, 278 `not_done` (of 803). The second pass (exact-size
scans, value-dependent learners, structure mode) and the third pass below brought the
remaining 279 targets (274 + 5 PTZ) to 177 compared and 102 `not_done` in this file; 19 more of them are
compared in `docs/coverage/bulk_remote.json` (long connections, below), 83 `not_done` in all. Of the 61
`implemented` identifiers added in the eighth pass, 60 are now `sdk_compared` and 1 stays
`not_done` (SET_CONNECT_POS_CFG: `serialize_mismatch`, see the table below).

For `vca_analytics`, `other_device` and `face_db` the coverage evidence says it plainly:
the serializer matches the SDK, but the owner has no device of that family, so support and
field meaning are unverified on hardware.

### What stays `not_done` (101 here, 82 with the long connections) and why

| Bench result | Count | Meaning |
| --- | ---: | --- |
| `remote_config_request` | 32 | every Get/Set*Config shape refused, but `NET_DVR_StartRemoteConfig` sends the identifier: a long-connection command. 18 of the 30 GETs are compared in `docs/coverage/bulk_remote.json` (section below; the coverage merge keeps the stronger status); the other 12 GETs and the 2 SETs stay not_done |
| `device_status_request` | 4 | same, through `NET_DVR_GetDeviceStatus`: reply format not measured |
| `refused_all_shapes` | 25 | no API sent a request (GET_WORK_STATUS: compared in `docs/coverage/bulk_remote.json`, eleventh pass) (GetDVRConfig 4..64 KiB, GetDeviceConfig condition 0..2048 x output 4..16 KiB, GetSTDConfig condition 0..1024, StartRemoteConfig in-buffer 0..4096, GetDeviceStatus condition 0..1024): face/record/alarm lists, playlists, ROI, users V52, security questions, test commands |
| `sdk_crashed` / `sdk_timeout` | 3 | SET_LAYOUTCFG (heap corruption), SET_START_VIDEOAUDIO (fast-fail 0xC0000409) on random and on zero structures; SET_USERCFG_V30 (no return in 20 minutes). GET_ALARM_RELATE no longer crashes with zero bodies, but then every length is accepted (empty list): now counted under `reply_shape_not_found` (tenth pass: request only at dwOutBufferSize 2312, nonzero items crash the SDK) |
| `serialize_mismatch` | 9 | structure->wire map not reproduced on every input (1 of them from the eighth pass: CONNECT_POS_CFG): user records whose names the SDK checks for duplicates as C strings (USERCFG, USERCFG_EX: the map is complete since the twenty-first pass; `xor_fields` closed USER_RIGHT_CFG and PRIVILEGE_PASSWORD), text-to-bitmap or computed fields (AID rules, CALIBRATION, OPERATION_TIME_CFG), SET_RULECFG_V42 measured with a 4-byte structure, IPADDR_FILTERCFG_V50 (verified at its measured size, left to the maintenance session: see the sixteenth pass) (sixteenth pass: PICCFG, PICCFG_EX, ALARM_RELATE and JPEG_CAPTURE_CFG_V40 closed; seventeenth: PICCFG_V40) |
| `reply_shape_not_found` | 10 | error 6 at every length below the boundary and 43 above it, with every size word and every single-byte change of the first 40 bytes (CCDPARAMCFG_EX, ISP_CAMERAPARAMCFG, FUZZY_UPGRADE, ...): content validated beyond the scan, or a second request (GET_SECURITY_CFG) |
| `view_mismatch` | 6 | wire->structure conversions outside the learned kinds: a default model name substituted for an empty string (DEVICECFG_V50), float formulas not matched (CAMERA_SETUPCFG) |
| `degenerate_empty_reply` | 4 | the SDK accepts the reply but writes no structure, or builds one without the body (AES_KEY); GET_IPADDR_FILTERCFG_V50 is measured (seventeenth pass) and left to the maintenance session; GET_CLOUDSTORAGE_CFG (508 zero bytes for any reply) is now compared "without data" by the maintenance session |
| `std_request_recorded` | 1 | XML-mode request whose body is built from a numeric field of the condition (CLOUD_URL cloud type): neither string nor `%04u` decimal slots |
| `request_recorded_list_or_conditionless` | 2 | GetDeviceConfig list form (dwCount 0xFFFFFFFF): request recorded, list reply format not measured (ALLSTREAM_SRC_INFO, STREAM_TRANS_STATUS; ALARMIN/ALARMOUT_STATUS: eleventh pass) |
| `no_single_request` / `request_form_unclear` / `condition_serialize_mismatch` / `pattern_rejected` / cross-check | 7 | request form not modelled, the validated-byte search found no accepted base (STREAM_ATTACHINFO_CFG, ...), or the native request differed from the SDK's (SET_VCA_DETION_CFG, demoted at generate time) |

The STD **structure mode** (byDataType 0: the SDK converts ISAPI XML to its C structures)
was not reproduced by the first pass; see the second pass below for the SET direction.

## Second pass (2026-11-27, same bench, black-box only)

`capture --redo` re-ran every identifier still `not_done` (plus the five PTZ leftovers)
with three additions; `tools/bulk_config_std_struct.py` adds the STD structure mode.

1. **Exact-size shape scan** (`fast_shape`). Many identifiers are refused with error 17
   unless the output (or parameter) size is exactly sizeof(structure) and the condition
   size exactly sizeof(condition) - the first pass always offered a 64 KiB buffer.
   GetDVRConfig/SetDVRConfig are tried with every size 4..64 KiB, then
   GetDeviceConfig/SetDeviceConfig with dwCount 1, every condition size 0..2048 (dwSize
   first) times every output size 4..16 KiB: about four million local calls per
   identifier, ~50 s, because a request the SDK sends is recorded by the fake peer before
   the call returns (no wait). Found for example: condition 72 (`NET_DVR_STREAM_INFO`-sized)
   + output 324 for GBT28181_CHANINFO, condition 76 (`NET_DVR_CHANNEL_GROUP`-sized) for the
   VCA/alarm-relate family, GetDVRConfig exactly 52 bytes for DEVICE_NET_USING_INFO. The
   paired SETs then use the GET's condition and size.
2. **Value-dependent conversions** (`tools/bulk_config_refine.py`), applied when the
   index-pattern map fails a check; each is kept only if the re-check improves, and the
   row is generated only when every compared input matches:
   - bit fields: the wire bit follows the *lowest bit* of the structure byte (`bl`), not
     "nonzero" (`pack`) or a shift-OR (`orw`) - chosen on the inputs already compared;
   - IPv4 text -> binary (`a4`): source offset found on the failing inputs, confirmed with
     one probe, byte order measured (both orders occur). The parser was measured with 35
     strings on SET_FTPCFG (test vectors in `test_native_bulk_config.py`): four `%d` parts
     separated by dots, each 0..255, blanks and `+` before a number and any trailing text
     accepted, leading zeros decimal (`010` = 10), anything else gives zeros. A text
     without NUL inside its 16 bytes whose result would depend on the bytes after the
     field, or a part longer than nine digits, is refused natively (never compared);
   - IPv6 text -> binary (`a6`): plain RFC 4291 forms; empty text or a character no IPv6
     form contains gives zeros; mixed dotted forms and zone ids are refused natively;
   - NUL-terminated strings (`z`): the SDK zeroes everything after the first NUL of the
     field (GET and SET); field bounds from NUL probes and a binary search;
   - value tables (`t`): a byte whose wire value is a function of the structure byte
     (e.g. RECORDCFG_V40 record type 6 -> 9), from a 256-value sweep;
   - GET floats in single precision (`g16`/`g32`, signed variants): float32 = wire
     BE16/BE32 / 10^n, found by a forward index over every wire offset (the first pass
     inverted the division and lost large values to float32 rounding).
3. **STD structure mode, SET direction** (`tools/bulk_config_std_struct.py`):
   SetSTDConfig with byDataType 0 needs dwInSize exactly sizeof(structure) (scan); the SDK
   then builds the XML from the structure and tunnels it (0x1170xx PUT, trailing NUL
   included in the block). For flat documents (`<Root version="2.0">` and one level of
   `<tag>text</tag>`) every structure byte is probed with 0x01 and 0x80, one-byte
   non-numeric fields are swept 0..255 (enum table, omitted element), others are LE
   integers or float32 printed with a fixed number of decimals. Checked on the zero
   structure and eight random structures (random values in the field bytes, other bytes
   zero). `bulk.write_struct(session, number, ch, abi, _allow_write=True)` (and
   `_allow_motion=True` for PTZ identifiers) renders and sends that XML; structures with
   nonzero bytes outside the measured fields are refused. Nested documents (schedules,
   time ranges) and the GET direction (XML -> structure) are not reproduced.

## Third pass (2026-11-27, same bench, black-box only)

The journal of the second pass was re-run on the identifiers still failing (38 more rows
verified, none lost). What was measured and added:

1. **GetDVRConfig without lpBytesReturned** (`Bench.read`). Several V40/V50 forms
   (RECORDCFG_V40, NETCFG_V50, NETCFG_MULTI(_V50), HDCFG_V50, AID_RULECFG_V41,
   SNMPCFG_V30) return TRUE, write the whole structure and leave lpBytesReturned
   untouched (a sentinel stays in place); the first pass read "0 bytes" and called them
   degenerate. The structure is now the extent the SDK writes, measured with two output
   fills (0x00 and 0xFF): bytes equal under both are written; a byte left unwritten
   inside the extent makes the read unusable (ALARMIN_PARAM_V50 stays not_done). The SDK
   also writes the structure beyond a smaller dwOutBufferSize: callers of the original
   SDK must size the buffer themselves.
2. **Strings split by a random NUL** (`provisional_copies`): output cells that the two
   index patterns decode to one source byte while the random pattern gave zero are mapped
   as copies, so that the string learner of the second pass finds the field.
3. **Fixed-prefix replies** (`variable_shape`, 14 GETs): replies accepted at any length
   (63 KiB included) where the SDK reads only a prefix. The measured shape is the shortest
   length L (size word BE32 = L tried first, then none) whose view equals the view of the
   same bytes extended by 4, 64 and 1024 random bytes, for two bodies. The native view
   accepts exactly L bytes (fail closed on any other length).
4. **Zero status word** (`z32` prefix): GET_PRESET_NAME is accepted only when the first
   DWORD of the reply is zero (each nonzero byte there gives error 6).
5. **Two-branch float conversion** (`f16k`): VCA SETs compute t = (int)(f * 10D) in single
   precision and send (t + 5) / 10 when t <= 65535, else (int)(f * D) in single precision.
   Found by bisection on the float32 bit pattern at 16 values (0.0035 .. 32.731, all in
   `test_native_bulk_config`), then confirmed on 612 values (0 differences inside the
   compared domain; 65.536 wraps to 0 in the SDK and is refused natively). The learner
   now tries it first and re-chooses the per-field mode after the bit fields are fixed.
   Fields whose small range made the offset-encoding probes read zero are found with small
   probe values whose offset is recovered from residues modulo 997 and 991.
6. **32-bit float words** (`f32t`/`f32r`): a probe above 65535 tells a BE32 field (ALARMIN
   and TAMPER_ALARMIN_PARAM, value / 10, truncated in single precision).
7. **Sequential bit words** (`sbd`/`sba`): masks built from byte arrays are not a plain OR.
   Measured on 8 random structures of SET_STORAGE_SERVER_SWITCH: for each source, by
   descending structure offset, bit n of the BE word is cleared and then the whole byte
   shifted by n is OR-ed in. Checked by the usual inputs on every row that uses it.
8. **OR tables** (`tor`): a bit-field cell whose sources (from the bit patterns, or found
   by bisection on a failing input) are each swept 0..255 on the zero structure; the cell
   is its zero value OR-ed with one measured table per source. Kept only when every
   compared input then matches.
9. **Seed-0 view in the SET checks**: the first structure sent (the SDK view of the
   seed-0 GET reply) is now one of the compared inputs; the generate-time cross-check had
   demoted five SETs whose float mode matched the other inputs but not this one.
10. **Other APIs** (`other_api`, classification only): when every Get/Set*Config shape is
    refused, `NET_DVR_StartRemoteConfig` (in-buffer 0..4096, no callback, handle stopped at
    once) and `NET_DVR_GetDeviceStatus` (dwCount 1 / 0xFFFFFFFF, condition 0..1024) are
    tried and the first request recorded: 32 long-connection and 2 device-status
    identifiers. Nothing is mapped for them.
11. **Structure-mode cross-check**: a structure-mode row whose native request differs from
    the SDK's for channel 2 or 13 is demoted at generate time (SET_LITESTORAGE and
    SET_RTMP_CFG write the channel into the XML body; the element map is learned on
    channel 1 only).

Bench requests are now read 2 ms after a call returns (the fake peer records a request
before it answers); the 20 ms wait is spent only when nothing was recorded.

## Fourth pass (2026-11-27, same bench, black-box only)

1. **Validated bytes** (`find_validated`, `learn_validated`): when the index patterns are
   refused, every byte of an accepted input (the size-search body for GETs, the first
   structure for SETs) is set to 0, 0xFF and a flipped value; the bytes for which one is
   refused are swept 0..255 (acceptance table) and held at their accepted value in the
   patterns; the output cells that follow such a byte get a 256-entry table from the same
   sweep. Checks add an input with the validated bytes at other accepted values. The native
   view / serializer refuses a value the SDK refused (`check_validated`). 15 GETs and 3 SETs
   of the 19 `pattern_rejected` rows are now compared (IOOUT_CFG, OBJECT_COLOR, AUX_AREA,
   VCA_DETION_CFG, SECURITYMODE, SET_PLAYLIST, SET_SCHEDULE_AUTO_TRACK_CFG, ...).
2. **Empty GetDeviceConfig condition**: GETs found with condition size 0 send their request
   with a non-NULL condition buffer of size 0 (a NULL buffer faulted in the SDK); the tail is
   a constant (`tail_const`, captured twice). FTPCFG_V40 is compared this way.
3. **Unchecked output size**: for some device GETs the SDK accepts a 1-byte
   dwOutBufferSize and still writes the whole structure; the structure is then the extent it
   writes (two fills), as for GetDVRConfig without lpBytesReturned. Two of the three rows
   found this way leave bytes unwritten inside the extent and stay not_done; the third is
   compared with its full 588-byte structure.
4. **Long connections that stayed silent** (ALL_REMOTECONTROLLER_LIST, FC, HISTORY_VALUE,
   ...): the SDK answers each device block with an 8-byte block of its own - kind 0x2000
   after a 1001 data block, 0x2001 after a 1000 end block - but neither the callback nor
   `GetNextRemoteConfig` (it returns 1002) delivered an item for data blocks with or without
   a count and items of 4..2048 bytes (zero or random). Solved in the seventh pass (GetNext
   mode, below).

## Login-dependent SETs and IPv6 text (2026-11-30, found by the maintenance capture)

1. **Bit 7 of login byte 86** (`login-gates` command, test_bulk_config_login_gate_fixtures.json):
   with that bit set in the second login reply the SDK sends another tail for some SETs
   (every byte, the size word included, looks encrypted; GETs do not change). Measured with
   four structures per SET under both logins: 22 dvr/device SETs and 3 STD SETs
   (SLAVECAMERA, SECURITY_QUESTION_CFG, GBT28181_SERVICE_CFG) change; SET_SNMPCFG_V30 did not
   change here but changed in the maintenance capture, so it is gated too. The layouts carry
   `login_gate`; `write`, `write_xml` and `write_struct` refuse before any I/O
   (`NotMeasured` with the bit set; `BulkConfigError` without the login reply body).
2. **IPv6 text** (`ipv6_text`, test_bulk_config_ipv6_fixtures.json): the SDK does not write
   Python's `ipaddress` form: `::1.2.3.4` (not `::102:304`) when the first 96 bits are zero
   and word 6 is not, `::ffff:a.b.c.d` after 80 zero bits and ffff, otherwise hex words
   with the first longest zero run as `::`. Rechecked on every 'v6' row (12 dvr GETs,
   DEV_NETINFO, CONNECT_LIST, ONLINEUSER_INFO, WIFI_CLIENT_LIST_INFO) with 13 edge-case
   addresses: equal to the SDK.

## Ninth pass (2026-11-30, same bench, black-box only)

1. **SET as the inverse of its GET** (`inverse_serializer`, layout keys `inverse_view`,
   `const_wire`; `camera_native_bulk_config.invert_view`): for SET_ALARMINCFG_V40 the wire
   the SDK sends for the structure its own GET view gives reads back through that view as
   the same structure, and every byte the view does not read is constant (0, 3, 108). The
   native body writes the copies back, sets the bitmap bits of the list entries and the
   flag 1 / second byte of each pair, and takes the other bytes from the SDK's wire; it
   is compared byte for byte on the GET views of four synthetic replies and of an
   all-zero reply. The native side refuses a structure that its own GET view would not
   reproduce (random structures: refused, so never compared). Compared this way:
   SET_ALARMINCFG_V40, SET_EXCEPTIONCFG_V40, SET_AUDIOCHAN_CFG (the last after its learned
   map failed). When the GET view leaves dwSize 0, SetDVRConfig refuses that structure
   (error 17): the SET inputs are then the GET views with dwSize set (`views_with_dwsize`);
   SET_PHY_RATIO is compared this way. SET_DOME_MOVEMENT_PARAM and SET_TEST_COMMAND refuse
   every structure tried with error 17.
2. **dwCount 0xFFFFFFFF status lists** (ALARMIN_STATUS): the number of entries comes from
   byte 55 of the login device information (0 on the bench's synthetic login, hence only
   an empty reply before); with it set to 2 the SDK returns count 2, but it accepts only
   all-zero reply bytes (1 or 2 of them; any nonzero byte, XML text or BE32 words give
   error 6). The item form is still not found: `request_recorded_list_or_conditionless`.
3. **Reply shapes refused at every length** (`reply_shape_not_found`): two causes measured.
   GET_PLAYPLAN_TEMPLATE refuses every length with a 64 KiB dwOutBufferSize (error 6) and
   accepts with 1 MiB (`LARGE_OUT`: the search is repeated with it), and its content is
   validated: the fixed synthetic body is refused at every length while some random bodies
   are accepted, so eight random seeds are tried per length below the boundary (`seeded`);
   5900 bytes, 57 validated bytes (one per 104-byte record must be nonzero, swept 0..255),
   compared. Still not found: ISP_CAMERAPARAMCFG and CCDPARAMCFG_EX (the GET1067 command
   0x111096 with a 496-byte reply: neither the 152-byte GET1067 body nor random, zero or
   0xFF bodies, a second size/version word at any offset or other reply header words are
   accepted), CHANS_RECORD_STATUS_CFG, VCA_DETION_CFG_V40 (lengths in the body); the device
   GETs FORENSICS_MODE, PREVIEW_SWITCH_CFG and ROI_DETECT_NUM give error 17 with a 1 MiB
   output and no dwOutBufferSize 4..70000 was accepted with a boundary-length reply.
4. **Both levers on every open GET** (2026-11-30): 1 MiB dwOutBufferSize (also when the SDK
   sends nothing with 64 KiB) and random seeds below the boundary (also on the device path)
   were applied to the 42 open GETs outside maintenance. Compared now: AES_KEY (80 bytes)
   and RECORDING_END_TIME (8 bytes) - the longest accepted length (`boundary_longest`)
   carries the data where the old search stopped at 0 bytes - and
   MULTI_STREAM_COMPRESSIONCFG (device path, 116 -> 36 bytes). RULECFG_V42 now sends a
   request (1 MiB) but its view is not reproduced; SELFCHECK_RESULT moved to the dvr path
   without an accepted length; ALARM_RELATE crashed the SDK with the larger buffer (its
   earlier row is kept). The six device GETs with error 17 at 1 MiB pass the output check
   at 64 KiB (error 6 there, so the condition is not the cause) and no seed was accepted.

## Tenth pass (2026-11-30, same bench, black-box only)

1. **Truncating channel lists** (`blistt` / `blistt1`): GET_RULECFG_V42 lists a 96-bit
   bitmap in 64 entries. With every bit set the SDK writes the first 64 channel numbers and
   the capacity as the count (measured; `bitmap_lists` checks it before using the kind).
   Below the capacity the kind behaves as `blist1`. It has no SET inverse (the truncation
   loses bits), so `INVERTIBLE` leaves it out. RULECFG_V42 is now `sdk_compared` (device
   path, 1 MiB output, PositionRule coordinates as `f16` /1000).
2. **ISP_CAMERAPARAMCFG and CCDPARAMCFG_EX** stay open. The SDK sends two requests:
   0x111096, which it accepts with a valid 152-byte GET1067 reply (the channel is the BE16
   at header bytes 30:32, as for GET1067), then 0x113007 with the channel as a BE32 tail.
   Every reply to the second request is refused: error 6 up to 12 bytes and error 43 above
   them, with zero, 0xFF, random (eight seeds per length) and GET1067-shaped bodies. A
   496-byte reply therefore cannot reach the SDK in this form.
3. **GET_ALARM_RELATE**: the SDK sends the request only when dwOutBufferSize is exactly
   2312 (2311, 2313, 4 KiB and 64 KiB to 512 KiB give error 17 with no request). This is why
   the 1 MiB retry found nothing. At 2312 bytes:
   - a reply whose first BE32 is zero, or has only its third byte set, gives error 6;
   - other first words are accepted;
   - the next BE32 is a count, written as LE32 at structure offset 4;
   - every item whose first two bytes are nonzero crashes the SDK (access violation)
     or returns error 43, at every length tried;
   - zero items leave the structure zero.

   Nothing comparable remains: still `reply_shape_not_found`.
4. **ISAPI login on the device GETs at 6/17** (FORENSICS_MODE, PREVIEW_SWITCH_CFG,
   ROI_DETECT_NUM, SCENECHANGE_DETECTIONCFG, VQD_LOOP_DIAGNOSE_CFG, ALARM_LINKAGE_CFG,
   SELFCHECK_RESULT; `tools/isapi_login_bench.py`, byLoginMode 1). Every one fails before
   any traffic: error 17, or 23 for the last two, at dwOutBufferSize 256 to 1 MiB. The
   control, MULTI_STREAM_COMPRESSIONCFG (`sdk_compared` on the private login), also gives
   17 without traffic. So in ISAPI login mode the SDK does not send GetDeviceConfig, and
   this login cannot tell these identifiers apart.
5. **dwCount 0xFFFFFFFF lists** (ALARMIN_STATUS / ALARMOUT_STATUS): with login byte 55 = 4
   the SDK returns count 4 and four zero 4-byte entries. It still accepts only 0..2 zero
   reply bytes. None of these was accepted:
   - fills of 1, 2 or 0xFF;
   - random bodies;
   - items 8..260 bytes long with an LE or BE dwSize at their head;
   - a leading 8/16/32-bit count or length word (LE or BE, values 0..64, lengths 1..40).

   The item form is still not found.

   The same one-bit-at-a-time scan was run in the eleventh pass on the device GETs stuck at
   6/17: FORENSICS_MODE, SELFCHECK_RESULT, PREVIEW_SWITCH_CFG, ROI_DETECT_NUM,
   ALARM_LINKAGE_CFG, SCENECHANGE_DETECTIONCFG and VQD_LOOP_DIAGNOSE_CFG. For each, the
   requests and the outcomes of zero and random bodies of 4..256 bytes were compared, at
   64 KiB and 1 MiB outputs. No bit changes anything. *Correction (twelfth pass):* five of
   them send their request only with their exact output size (28, 168, 660, 956 and 984
   bytes), so at these outputs that scan never reached them. Their replies were found
   later with the frame (twelfth pass, below).
6. **GET_WORK_STATUS_V50: the structure in the start reply** (long connection, delivery
   `reply`; `tools/bulk_remote_capture.py`, `camera_native_bulk_remote.reply_view`). There
   are no blocks: the SDK takes the reply to the start request 0x111070 (status 1) as the
   whole status. It hands one data callback with the 490264-byte structure between the
   status callbacks 1001 and 1000. A status-13 reply gives status 1003 and no structure.

   The body -> structure view was learned on 65000-byte random bodies:
   - 107 BE32 words;
   - six IPv4 and six IPv6 addresses written as text;
   - two bits of body byte 11668;
   - two byte-flag lists (new kind `flist1`). Body bytes 11408..11567 list channels
     1..160 from structure offset 457108, and bytes 11568..11663 list channels 1..96 from
     473620. Only the value 1 lists an entry; the entries are LE32 and ascending, and free
     entries are 0xFFFFFFFF.

   What was measured about the body length:
   - the SDK reads 11669 body bytes; random tails after them change nothing, and the last
     byte does matter;
   - shorter bodies read as if zero-padded (compared at 0, 1, 7, 100 and 11668 bytes);
   - a body of 1 MiB - 16 bytes is accepted.

   Compared on three random bodies with random flags, all-0xFF and all-zero.

## Eleventh pass (2026-11-30, same bench, black-box only)

1. **SET_RECORDCFG: one translated value in every time slot.** The record-type byte of
   each time slot (structure bytes 10, 14, ..., 30, then every 8 bytes from 34 to 256: 35
   cells) is copied except that 6 is sent as 9. The refiner found the table on the one
   cell a random input hit. `same_table_cells` (tools/bulk_config_capture.py) now tries a
   found table on every other one-byte copy, writing the values it changes. A cell that
   follows them is swept 0..255 and becomes a 't' segment only if the whole sweep equals
   the table and no other wire byte moves. SET_RECORDCFG is `sdk_compared`.
2. **GET_WORK_STATUS (6189)** was refused at every shape up to 64 KiB. GetDeviceConfig
   sends it only when dwOutBufferSize is exactly 490264, the structure size of
   GET_WORK_STATUS_V50. 490263, 490265 and 64 KiB give error 17 and no request; dwCount
   and the condition are not sent. Measured with `tools/bulk_remote_capture.py twin`:
   - the request equals the V50 start request 0x111070;
   - the structure equals the V50 reply view on the V50 check bodies, on bodies of 0, 1,
     7 and 100 bytes, and on the longest accepted body;
   - bodies up to 11704 bytes give item status 0, longer ones item status 43;
   - a status-13 reply gives item status 23.

   The native reader uses the V50 layout with `max_body` 11704, and the row is compared
   in `docs/coverage/bulk_remote.json`.
3. **Login bits and the dwCount 0xFFFFFFFF lists.** Every bit of the second login reply
   was set alone, with byte 55 = 4. For ALARMIN_STATUS, ALARMOUT_STATUS and
   ALLSTREAM_SRC_INFO, ten fixed reply bodies were read each time, and the requests,
   acceptances and outputs were compared:
   - byte 55 is the ALARMIN entry count and byte 56 the ALARMOUT count (old form);
   - bit 7 of byte 86 refuses the empty reply;
   - bit 5 of byte 65 switches both status lists to another exchange;
   - ALLSTREAM_SRC_INFO changes with no bit.

   **The bit-65.5 exchange** (`camera_native_bulk_config.read_all_list`, layout table
   `ALL_LISTS`):
   - one request: 0x111942 for ALARMIN, 0x111943 for ALARMOUT, tail BE32 0xFFFFFFFF;
   - the reply is BE32 n followed by n BE32 words; the 1028-byte structure is LE32 n, the
     words as LE32, then zeros up to 256 entries;
   - a body shorter than its count reads as if zero-padded; bytes after the n words are
     ignored;
   - n = 257 gives error 43; a huge count crashes the SDK (never sent natively);
   - statuses 13, 2 and 0 give errors 23, 2 and 9;
   - dwOutBufferSize below 1028 truncates the copy, and only dwCount 0xFFFFFFFF with no
     condition is accepted.

   Compared on ten check bodies (`count_word_input`, error 43 included). Without the bit
   the SDK sends 0x11000 then 0x111906 and accepts only 0..2 zero reply bytes. That
   exchange is not modelled: the native reader refuses it before any I/O.
4. **Sizes above 64 KiB** (`large_shape`). The exact-size scans stopped at 64 KiB; GetDeviceConfig and SetDeviceConfig with
   dwCount 1, no condition or a 4-byte channel condition, every size 65537..4 MiB, were
   run on the GETs and SETs refused at every shape:
   - GET_ALL_PLAYLIST (output ≥ 266200, request 0x111a1d) and GET_ALL_PLAYPLAN_TEMPLATE
     (≥ 295000 = 50 × 5900, the GET_PLAYPLAN_TEMPLATE structure, request 0x111a21) now send
     their request with the channel as a BE32 tail. Their replies are accepted at
     variable lengths;
   - **GET_ALL_PLAYPLAN_TEMPLATE is compared** (`tools/bulk_config_capture.py prefixed`).
     The SDK skips the first 4 reply bytes (two random prefixes give the same structure)
     and reads one GET_PLAYPLAN_TEMPLATE reply after them. The 295000-byte structure is that
     reply's view (shifted layout, the 57 validated bytes included) followed by zeros. A
     count in the prefix fills no further record, extra bytes are ignored, and, as for the
     single GET, shorter bodies are accepted too. Natively only 5904 bytes are accepted;
     the comparison used the standard check bodies;
   - **GET_PLAYLIST and GET_ALL_PLAYLIST are compared** (`tools/bulk_config_capture.py
     counted`, then `prefixed`). GET_PLAYLIST (5324-byte reply with a BE32 size word) holds
     64 records of 80 bytes behind a count byte (wire byte 6, copied to the structure).
     Record i is written only while the count is above i; otherwise the SDK leaves it zero
     (new segment kind `cgate`). The byte the SDK validates in each record (10, 90, 170,
     ...) is checked only for records inside the count (`validated_gate`); counts above 64
     write all 64 records. Measurement:
     - the count byte is the one whose zero wipes the most cells;
     - each record cell gets the smallest count that writes it, checked on two bodies;
     - the view was learned with the count held at 255, and the cells that copy the count
       were found with counts 3 and 77.

     Compared on the standard bodies (random counts) and on counts 0, 1, 5, 63, 64 and 255,
     23 bodies. GET_ALL_PLAYLIST (≥ 266200 = 50 × 5324) reads it as GET_ALL_PLAYPLAN_TEMPLATE
     reads its single GET: 4 ignored bytes, then one GET_PLAYLIST reply. The size word of
     that reply is checked by the SDK: bytes 6 and 7, each swept 0..255 with the others in
     place, refuse only 0 (validated tables). Compared on the same 23 bodies;
   - GET_RECORD_INFO faults in GetDVRConfig from 64 KiB on and sends nothing;
   - TEST_DEVMODULE, GBT28181_ALARMINCFG, ROI_DETECT and the eleven refused SETs
     (AUTOFOCUS_TEST, ENISSUED_DATADEL, TRANS_TYPE, INPUTSTREAMCFG(_V40), VIDEO_EFFECT,
     ROI_DETECT, GBT28181_ALARMINCFG, TEST_DEVMODULE, CHANS_RECORD_STATUS_CFG,
     PLAYPLAN_TEMPLATE; dwSize at the head) stay refused up to 4 MiB. They stay refused with
     every single bit of the login reply set too: sizes 4..4096 on Get/SetDVRConfig and
     Get/SetDeviceConfig (4-byte channel condition), no request.
5. **SETs as the inverse of their GET**: the SETs whose GET is compared were checked.
   - SET_RECORDCFG is compared now (point 1);
   - SET_OBJECT_COLOR (a 2-byte constant GET view) is rejected by its patterns;
   - SET_DOME_MOVEMENT_PARAM and SET_TEST_COMMAND refuse every structure (error 17);
   - SET_PLAYPLAN_TEMPLATE sends nothing up to 4 MiB.

   The other SETs the coordinator listed (CHANS_RECORD_STATUS_CFG, JPEG_CAPTURE_CFG_V40,
   ROI_DETECT, FORM_DATA, CAMERA_SETUPCFG, TEST_DEVMODULE, GBT28181_ALARMINCFG,
   ALARM_RELATE) have no compared GET to invert.
6. **GET_CAMERA_SETUPCFG: affine floats** (new segment kinds `f32a` / `f16a`, step =
   [divisor, offset]). Structure floats 12, 16 and 20 are float32(unsigned wire BE32 /
   1000 - 360), computed in double precision; a zero word reads -360.0. The formula matched
   1200 random words. `bulk_config_refine.affine_float` now tries an offset on unmapped
   float cells, taking the coarsest rounding (integer first) that reproduces every
   pattern; float32 rounding of large values had hidden small offset errors (-360.003).
   GET_CAMERA_SETUPCFG is compared. **SET_CAMERA_SETUPCFG is compared too**, with the
   float rule the maintenance session measured on SET_CALIBRATION
   (`camera_native_fn_getset.milli32`, commit 18c2c4f), copied as
   `camera_native_bulk_config.milli32`:
   - w = the low 32 bits of int64(float32(x × 1000)), x = float32(value + offset);
   - plus 1 when int64(float32(x × 10000)) - 10w (32-bit) is ≥ 5.

   It reproduced the 2400 bench samples (900 one float at a time, 1500 three at a time):
   - zero sends 360000;
   - values below -360 go out as signed words and NaN as 0;
   - large values gain the +1 the float32 product alone missed.

   `affine_set_floats` puts it on the SET twin of every GET `f32a` field (segment `m32a`,
   offset = -GET offset) and of every GET `f32` /1000 field (offset 0). The truncating
   `f32t` the learner had chosen for BE32 fields 36/40/48 missed the +1 on large values.

## Twelfth pass: plausible-value sampling (2026-11-30, same bench, black-box only)

The preview session unlocked FindFaceMatchAlarm by sampling structures with plausible
values per field type, then reducing the sample to the validated fields: its error 17 came
from two validated NET_DVR_TIME blocks (month or day 0), not from dwSize. Field names
are not available here (black box, no vendor headers), so type-agnostic plausible fills
were used:
- LE32 1 everywhere;
- bytes 1;
- LE16 1;
- NET_DVR_TIME cycles (2020, 1, 1, 0, 0, 0, at two alignments);
- random LE32 drawn from {0..4, 12, 28, 2020};
- for replies, the same in big endian, with an LE or BE size word at the head.

Results:
- **The 14 SETs refused at every shape** (TRANS_TYPE, ENISSUED_DATADEL, AUTOFOCUS_TEST,
  TEST_DEVMODULE, PLAYPLAN_TEMPLATE, DOME_MOVEMENT_PARAM, TEST_COMMAND, OBJECT_COLOR,
  INPUTSTREAMCFG(_V40), VIDEO_EFFECT, ROI_DETECT, GBT28181_ALARMINCFG,
  CHANS_RECORD_STATUS_CFG). Every size 4..64 KiB was tried with each fill and dwSize at the
  head, on SetDVRConfig and SetDeviceConfig (4-byte channel condition): no request.
  - The only packets seen were 0x10200. They arrive about 3 to 4 minutes into a session
    whatever the size or content; replays of the same structure send nothing. They are the
    session keep-alive, not a request.
  - SET_OBJECT_COLOR faults in SetDVRConfig on every 4-byte fill.
- **The four GETs refused at every shape** (TEST_DEVMODULE, ROI_DETECT,
  GBT28181_ALARMINCFG, RECORD_INFO). GetDeviceConfig with plausible conditions (4..256
  bytes, dwSize/channel heads, time cycles) and outputs of 4..4096 bytes: no request. The
  same scan finds GET_ALARM_RELATE (condition 76, output 2312) at once, so the scan itself
  works.
- **The seven device GETs at 6/17** (FORENSICS_MODE, SELFCHECK_RESULT, PREVIEW_SWITCH_CFG,
  ROI_DETECT_NUM, ALARM_LINKAGE_CFG, SCENECHANGE_DETECTIONCFG, VQD_LOOP_DIAGNOSE_CFG). Every
  reply length below the error-43 boundary was tried with each plausible big-endian fill,
  at 64 KiB and 1 MiB outputs: none accepted. *Correction:* five of them send only with
  their exact output size (journal `out_size`), so these outputs never reached them.

**Follow-up (same day):**
- **Per-field random sampling.** Each trial drew every DWORD, WORD or byte from a mixture:
  0, 1, 0..15, years 2000..2037, months 1..12, days 1..28, hours 0..23, 0xFFFFFFFF and
  random. A random size (multiple of 4, up to 16 KiB) and dwSize at the head (80 %) were
  used. There were 200,000 structures per identifier in 8 processes, with a 20-minute cap.
  - The 13 SETs and the 4 GETs (random condition and output size) sent no request.
  - **SET_OBJECT_COLOR passed** (0x115088 at 144 bytes, 7 of 200,000 structures on the
    SetDeviceConfig path): the SDK validates one structure byte. `device_set` now falls
    back, like the dvr SET, on `learn_validated` with the first accepted structure as the
    base. SET_OBJECT_COLOR is compared (one validated byte, 12 checks).
- **Framed replies** (the frame the maintenance session found on VCA GETs, 18d0ef8): a BE16
  equal to the reply length - 4 at offset 0, at the exact output size. New header form
  `u16m4`, plus a zero-content base when random bodies are all refused (`zero_base_size`):
  - **GET_ROI_DETECT_NUM** (664 → 660 bytes), **GET_ALARM_LINKAGE_CFG** (320 → 316) and
    **GET_SELFCHECK_RESULT** (36 → 32) are compared;
  - **GET_PREVIEW_SWITCH_CFG** is accepted only with the rest of the body zero at first.
    From that base, 172 → 168 bytes with one validated byte, compared;
  - **GET_FORENSICS_MODE**: from the zero base, a BE32 word = length - 4 (`u32m4`), 32 → 28
    bytes, compared.

  SCENECHANGE_DETECTIONCFG and VQD_LOOP_DIAGNOSE_CFG are VCA rows compared by the
  maintenance session (18d0ef8).
- **Login gate on a GET** (maintenance report 18d0ef8, checked on the bench):
  GET_AID_RULECFG_V41 sends 0x115035 instead of 0x1000b5 with bit 3 of login byte 64.
  `read()` now refuses a gated GET before any I/O (`GET_LOGIN_GATES`).

## Thirteenth pass: frames on every open GET (2026-11-30, same bench, black-box only)

The frames of the twelfth pass were applied to every open GET of these families: header
forms `u16m4`, `u32m4` and the new `u16m2` (BE16 = length - 2), the zero-content base, and
the device path with the 76-byte condition.
- `zero_base_size` now runs on the GetDVRConfig path too (it had been on the device path
  only).
- Both paths search the validated bytes from a zero base as from a seeded one.
- **GET_AUDIO_NAME is compared.** GetDVRConfig returns TRUE without writing the structure.
  GetDeviceConfig with the 76-byte condition sends 0x113415 in the SDK's internal form
  (BE32 1, BE16 76).
  - The SDK accepts replies of every length but writes the 100-byte structure (dwSize, then
    body bytes 4..35) only when the BE16 at the head is at least 100. Otherwise it leaves
    the structure zero.
  - The size search had kept the longest unframed reply, whose random head word wrote or
    did not write the structure.
  - Two capture steps were added:
    - `device_condition_get`: when the dvr path is degenerate, try the 76- and 4-byte
      conditions;
    - `framed_retry`: when the view or the reply does not reproduce the SDK, measure
      again the replies framed with the structure size (u16/u32 = S; u16m2/u16m4/u32m4 at
      S + 2/4).
  - Verified with the `u16` frame at 100 bytes, 4 checks.
- Still open:
  - CCDPARAMCFG_EX and ISP_CAMERAPARAMCFG: second exchange refused;
  - CHANS_RECORD_STATUS_CFG: no frame accepted;
  - ALARMIN_PARAM_V50, JPEG_CAPTURE_CFG_V40 and SNAPINFO_CFG_V40: degenerate (the SDK does
    not check dwOutBufferSize and leaves bytes unwritten);
  - STREAM_ATTACHINFO_CFG: no validated base;
  - ALARM_RELATE: the SDK crashes on the framed replies tried, so the earlier row is kept;
  - the refused and long-connection GETs, as before.
- A raw scan of every dwOutBufferSize with the six frames proved unreliable. After
  thousands of calls the SDK sent requests only at scattered sizes, so the per-identifier
  capture steps above were used instead.

## Fourteenth pass (2026-12-01, same bench, black-box only)

None of the open identifiers is on a server route (docs/SERVER_SDK_SURFACE.md), so they
were taken in family order. Levers already used up were left out: zero base, frames and
output-size scans.
1. **Internal form with the 76-byte condition.** The four GETs refused at every shape were
   tried with GetDeviceConfig (dwCount 1 and 0xFFFFFFFF; condition at the default, dwSize +
   channel, and channel only) and outputs of 4 bytes..1 MiB. The thirteen refused SETs were
   tried with SetDeviceConfig and structures of 4..64 KiB (dwSize at the head, zero and
   LE32-1 fills). No request. The same scan sends GET_AUDIO_NAME at once.
2. **Login bits one at a time on the request form** of the open GETs. ISP_CAMERAPARAMCFG and
   CCDPARAMCFG_EX change request with bit 3 of byte 65, bit 6 of byte 68 (0x113041) and
   bit 7 of byte 79 (0x111098), but no reply length is accepted under them.
   **GET_ALARMIN_PARAM_V50 is compared** under bit 7 of byte 95. It then sends 0x111d3a
   instead of 0x111d2d, and the reply is 804 bytes with a BE32 size word → a 1268-byte
   structure, 4 checks. With the plain login GetDVRConfig returned TRUE without writing it.
   The capture keeps such rows in `LOGIN_VARIANTS` (`survey_with_login_variant`). The
   layout carries `login_require`, and `read()` refuses before any I/O when the login
   reply lacks that bit.
3. **SET bits from validated flags.** In SET_REMOTECONTROLLER_PERMISION_CFG, structure bytes
   24..28 accept only 0/1 and become bits 0..4 of wire byte 24. The learner holds
   validated bytes at their base, so it had seen a constant there. `validated_flag_bits`
   sets each such byte to 1 alone and maps the wire bit that turns on ('b1'). The SET is
   compared, 8 checks. SET_DOME_MOVEMENT_PARAM, SET_TEST_COMMAND and SET_PLAYPLAN_TEMPLATE
   (compared GETs) stay refused locally (point 1).
4. **Long connection GET_GOP_INFO.** Block 26 ends the session with status 1000. Data
   blocks of kind 27 and 1001, with and without a BE32 count, were tried with items framed
   by BE16/BE32 length words (length or length - 4, zero and random content, 4..4096
   bytes): no item produced a data callback (all lengths tried, 895 s). GOP_INFO stays open.
5. **Variable-length items** (GET_THUMBNAILS, other_device). Items were tried with a length
   word at the head (BE32/BE16/LE32 = L or L - 4/L - 2, or BE32 at offset 4), checking whether
   two random tails after L give the same structure. They do not: every item is accepted
   (the all-zero 4096-byte one too), and the 280-byte structure keeps depending on bytes
   past L, so no head word bounds the item. It stays `item_length_unclear`.

## Fifteenth pass (2026-12-01, same bench, black-box only)

1. **dwSize at the exact size with the 76-byte condition** (the lever that closed the
   maintenance session's SET_FACE_DETECT). For the refused rows here it was already covered in
   the fourteenth pass: SetDeviceConfig with the 76-byte condition and dwSize equal to every
   size 4..64 KiB, and the refused GETs with a dwSize-headed 76-byte condition. No request.
2. **Login bits, one at a time, on every open row.** For each of the 2016 single-bit
   logins:
   - the 14 refused SETs (LAYOUTCFG included) and the 4 refused GETs were tried at every
     size 4..16 KiB (dwSize at the head) on Get/SetDVRConfig and Get/SetDeviceConfig with
     4- and 76-byte conditions;
   - the start request of the 7 open long connections was recorded.

   Only one bit changes anything: bit 2 of byte 94 makes GET_THUMBNAILS start with
   0x111173 instead of 0x116404. Under that login the long-connection survey accepts no
   item (callback mode), so it stays open.
3. **SET_LAYOUTCFG** (was `sdk_crashed`). The base pass of that scan showed SetDVRConfig
   accepting it at 9912 bytes, dwSize at the head: command 0x1119a6, a 9948-byte request.
   400 random structures in a row are accepted without a crash. The capture now uses that
   size (`EXTRA_SET_SIZES`), but the SDK corrupts its heap (0xC0000374) on the third
   index-pattern structure after the two zero ones. So it stays `sdk_crashed`, with the
   shape recorded here.

## Sixteenth pass (2026-12-01, same bench, black-box only)

1. **One process per structure for the crashing SETs** (`isolated-set`, `IsolatedBench`:
   login, one SetDVRConfig, exit). SET_LAYOUTCFG at 9912 bytes still faults on an
   index-pattern structure written alone in a fresh process: the same pattern sometimes
   passes and sometimes crashes before the call returns. So it is the content, not only the
   sequence; the 400 random structures that passed in a row were just luckier.
   SET_START_VIDEOAUDIO takes structures from 44 bytes on (12..40 bytes: fast-fail crash in
   SetDVRConfig). It crashes during the call even on the zero structure in a fresh process.
   Both stay `sdk_crashed`; the capture keeps the measured sizes (`EXTRA_SET_SIZES`) and
   the isolated mode for later.
2. **GET_THUMBNAILS: item = BE32 length + buffer**, the frame of the maintenance session's
   GET_FACE.
   - The 280-byte structure was not reproducible before because it holds an 8-byte pointer
     (bytes 272..279) to the SDK's copy of the buffer, which changes on every call.
   - With the pointer masked: a constant template (LE32 2 at 0), the length as LE32 at 268,
     everything else zero.
   - Bytes after the announced length are ignored and a shorter item is refused; 1 MiB is
     accepted.
   - But the buffer the pointer designates, read inside the data callback, is all zeros
     whatever the item bytes.
   - The structure is reproduced and the buffer content is not modelled, so the row stays
     open (`length_buffer_mismatch`, `tools/bulk_remote_capture.py`
     `length_buffer_survey`).

   Under the login with bit 2 of byte 94 (start 0x111173) no item was accepted.

   Follow-up (same day):
   - The pointed memory read after the callback returns and after NET_DVR_StopRemoteConfig:
     after Stop the read raises an access violation (the copy is freed); before Stop it is
     still all zeros.
   - NET_DVR_GetNextRemoteConfig with a caller buffer (pointer at 272..279, capacity as LE32
     at 268): status 1002 only, nothing written.
   - The bytes around the pointer hold no item data either.

   The row stays `length_buffer_mismatch`.
3. **SET_ALARM_RELATE: a terminated list** (`tlist` in the SET layout, measured by
   `terminated_list` in `tools/bulk_config_capture.py`).
   - The 2312-byte structure holds 512 LE32 entries from offset 8 (offset 84 of the
     condition + structure source). The first entry equal to 0xFFFFFFFF ends the list.
   - The SDK sends the 220-byte head, then the entries before the terminator as BE32 (wire
     220 + 4 i). Their number goes as a BE32 at wire 88: 512 with no terminator, which is
     why the learned map saw a constant 2 at byte 90.
   - Measured by setting each 4-aligned structure field alone to 0xFFFFFFFF. Every entry i
     gives a body of 220 + 4 i bytes, and no other field changes the length.
   - 22 checks byte-identical: the default inputs plus terminators at entries 0, 1, 5, 256
     and 511 on random1, random2 and ones. The row is now `verified`.
4. **SET_JPEG_CAPTURE_CFG_V40 and SET_IPADDR_FILTERCFG_V50: structure size from a guard
   page** (`device_read_extent`, `param_extent` in the row).
   - SetDeviceConfig accepted any parameter size on both, so the exact scan stopped at 4
     bytes. The SDK then read past that buffer and put the bytes it found on the wire.
   - Eight identical calls with a zero 1024-byte JPEG structure gave 7 distinct bodies,
     with 306 of 884 bytes varying. With 16 KiB and with 256 KiB the bodies are identical.
     IPADDR_FILTERCFG_V50 behaves the same: 835 bytes vary at 4 bytes, none at 2048.
   - The zero structure is placed right before a PAGE_NOACCESS page. The smallest 4-byte
     size that neither faults nor loses the request is what the SDK reads: 100132 bytes for
     JPEG_CAPTURE_CFG_V40 and 1048 for IPADDR_FILTERCFG_V50.
   - Learned at those sizes, both were `verified` on the bench: body 884 and 1052 bytes,
     nothing unmapped, 7 of 7 checks byte-identical.
   - JPEG_CAPTURE_CFG_V40 is generated from this journal.
   - IPADDR_FILTERCFG_V50 is a `maintenance` row that the maintenance coverage still lists
     as `not_done`, and the cross-file coverage test refuses the clash. Its row here stays
     the old `serialize_mismatch`, and the measurement was handed to the coordinator: size
     1048, the same capture subcommand reproduces it.
   - The capture now runs this measurement whenever the exact scan's device size is 4
     bytes or less.
   - It also repeats the first check input 8 times on every SET still left
     `serialize_mismatch`. If the bodies differ, the result is `sdk_nondeterministic_wire`;
     no row has it now.
5. **SET_PICCFG and SET_PICCFG_EX: clamped OSD points and rectangles** (`pt16`/`rc16`,
   `clamped_points`).
   - The bytes the learner saw as packed constants ('or'/'tor') are LE16 coordinates sent
     as BE16 and clamped to a 704 x 576 frame. A point (x, y) becomes (min(x, 704),
     min(y, 576)).
   - A rectangle (x, y, w, h) also has its size clamped to what is left of the frame after
     the clamped origin: (min(w, 704 - x), min(h, 576 - y)). 100 rectangles (random 16-bit
     values and values around the frame) matched this rule with no exception.
   - Each candidate 4-byte block is probed on the zero structure: (65535, 65535) gives the
     frame and (1, 2) comes back unchanged. Two consecutive points whose second one comes
     back as (W - 100, H - 100) after (100, 100) in the first are a rectangle.
   - SET_PICCFG has 2 points and 2 rectangles; SET_PICCFG_EX has 2 points and 5
     rectangles. Both are now `verified` on every check input.
   - SET_PICCFG_V40 stays `serialize_mismatch`. Its learned map holds the coordinates as
     constants (02 c0 02 40 on every pattern), so the probe has no origin to start from, and
     wire 1960..1967 depends on structure bytes the learner held fixed.
   - The milli16/milli32 rounding and the 73 8B 55 44 XOR key fit none of this session's
     other mismatching rows. SET_CONNECT_POS_CFG has 132 unmapped bytes (packed bits), not
     a rounding problem.
   - IVMS_MASK_REGION and IVMS_BEHAVIORCFG were closed by the maintenance session
     (a66cdd5) and were not touched here. The same goes for the other `vca_analytics`
     rows.
6. **The GetNext output-buffer tip from VQD_DIAGNOSE_INFO** (output buffer no larger than
   the item).
   - GET_THUMBNAILS, items of 16 and 64 bytes: GetNext returns 1002 at every output size
     from 4 to 1024 bytes, including 268..284.
   - GET_GOP_INFO: items of 4..256 bytes (kind 27 with and without a count, kind 1001),
     output equal to the item, item − 4 and 64 bytes. Nothing was delivered.
   - Both rows keep their result.

## Seventeenth pass: the guard page on every measured size (2026-12-01, same bench, black-box only)

The sixteenth pass showed that a size the SDK does not check says nothing about the
structure. This pass therefore measures what the SDK actually reads or writes on this
session's open rows and on the verified rows whose size came from a scan, using the guard
page.
- The buffer ends right before a PAGE_NOACCESS page (`GuardPage`). The smallest size that
  neither faults nor loses the request is the extent.
- Text fields are read up to their NUL, so the extent depends on the content. SET_SOCKS_CFG
  reads 169 bytes of a zero structure and 263 of a filled one. The measurement is therefore
  the largest over a zero and an 0x41 fill (`guarded_extent`); a fill the SDK refuses is
  skipped.

1. **Device GETs that leave bytes unwritten** (`device_write_extent`).
   - Before, the two-fill extent stopped the row at the first hole (`degenerate_empty_reply`).
     Now the structure is what the SDK writes up to the guard page.
   - The bytes it leaves unwritten keep the caller's value. The SDK output is read from a
     zeroed buffer, which is what the native view writes, and their count is kept in
     `out_extent`.
   - GET_SNAPINFO_CFG_V40: 12 bytes, 6 of them unwritten. `verified`.
   - GET_JPEG_CAPTURE_CFG_V40: 102160 bytes, with 1740 unwritten at 100148..101887. Its
     880-byte reply now maps mostly to 128-bit channel bitmaps written as index lists
     ('blistn1', 2048 bytes each). 166 wire bytes stay unmapped, so the row moves from
     `degenerate_empty_reply` to `view_mismatch`. The capture took about an hour
     (`--item-timeout 5400`).
   - GET_IPADDR_FILTERCFG_V50: 1048 bytes, 18 unwritten (6..23), verified in a separate
     journal. Measurement only: the closure belongs to the maintenance session.
   - GET_CLOUDSTORAGE_CFG checks the output size (exactly 508). It accepts replies of 0..392
     bytes and writes 508 zero bytes whatever their content, so there is nothing to map: it
     stays `degenerate_empty_reply`.
2. **SETs whose size came from a scan.**
   - SET_SNAPINFO_CFG_V40 was `verified` with a 4-byte structure, but the SDK reads 12
     bytes (as many as the GET writes). Recaptured at 12: `verified`.
   - SET_POE_CFG was `verified` with 1 byte (set_extent: only byte 0 changes the request),
     but the SDK reads 17 bytes of a zero structure. Recaptured at 17: `verified`, 7 of 7
     checks.
   - A device SET now takes the paired device GET's size when that one is larger: the GET
     writes the structure whole and the SET ignores its tail.
   - Checked unchanged: SET_ALARMIN_PARAM_V50 759, SET_AUDIO_INPUT 3,
     SET_ESATA_MINISAS_USAGE_CFG 116, SET_WD1_CFG 5 and SET_SOCKS_CFG 263 are the
     journal sizes. SET_MULTI_STREAM_COMPRESSIONCFG reads its 4 bytes. SET_PINCMD sends no
     request on a zero or 0x41 structure.
   - SET_JPEG_CAPTURE_CFG_V40 recaptured at 102160 bytes, the size the GET writes, with no
     condition as for the GET: `verified`, 7 of 7 checks. The SDK reads 100132 of them.
3. **SET_PICCFG_V40: 77032 bytes and clamped coordinates.**
   - set_extent had found 33724 bytes, but its 64 KiB random structure could not show a
     read past 64 KiB. The SDK reads 77032 bytes (guard page, both fills).
   - At 33724 it was reading heap past the buffer. The constants learned at wire
     1952..1965 changed from one capture to the next, and the SDK sent zero there.
   - At 77032 the coordinates still come back as the constant 704/576 on every pattern.
     `clamped_points` now finds their origin by bisection: the shortest prefix of the zero
     structure whose LE16 words all set to 100 makes the wire x 100.
   - Found: points at wire 108 (structure 108), 1936 (152) and 1964 (77028, the last
     four bytes), and rectangles at wire 1900, 1908, 1916 and 1924 (structure 116, 124, 132,
     140), all on 704 x 576.
   - The generate-time cross-check then refused the zero structure. The SDK sends 1 at wire
     120, 368, 1384 and 1656, where the learned map had a constant 0.
   - These are 12-byte bitmaps built from LE32 index lists at structure 176, 16988, 41276
     and 60212 (`ilist`, `index_lists`). Each index below 96 sets its bit, lowest bit
     first. The first 0xFFFFFFFF ends the list, which holds at most 4128 indices. The zero
     structure is index 0 everywhere, so it sets bit 0.
   - Byte 41266 gates the last two lists: with 0 they are built, with 2..255 they are zero,
     and with 1 the SDK refuses the write (error 17). The native encoder refuses that value
     too, before any I/O.
   - Random patterns never hold an index below 96, so only the zero structure showed this.
     12 more structures with short lists, terminators, skipped indices and the gate were
     byte-identical (or refused on both sides).
   - The bisections retry a lost request once (`retrying`). In a long capture the bench's
     keep-alive packet had made one call fail, and the point at 1936 was lost.
   - `verified`, 7 of 7 checks, nothing unmapped, and it passes the cross-check.
   - camera_native_piccfg_set.py (another module, not changed here) works on a 7752-byte
     structure for this identifier.
4. The capture takes `--item-timeout` (default 1200 s) for the large structures.

## Eighteenth pass (2026-12-01, same bench, black-box only)

1. **The guard page on every verified row of this session's families.**
   - SETs: 153 verified rows, dvr and device path, `guarded_extent` with a zero and an 0x41
     structure.
     - 138 check the size: no smaller buffer is accepted.
     - 8 read exactly their size.
     - 7 read less than their structure; the unread tail is harmless. These are
       ALARM_CAMCFG, COMPRESSCFG, EVENTCOMPCFG, JPEG_CAPTURE_CFG, RECORD_PACK,
       SCHED_CAPTURECFG and STREAM_CABAC.
     - None reads more, so after SOCKS_CFG and POE_CFG no other row was measured short.
   - GETs whose size came from the bytes written: ALARMINCFG_V40, EXCEPTIONCFG_V40,
     MULTI_STREAM_COMPRESSIONCFG, RECORDCFG_V40 and SNAPINFO_CFG_V40. The write extent
     before the guard page equals the journal size with the default, a random and an
     0x41 reply.
2. **GET_CLOUDSTORAGE_CFG: no login bit, no other status.**
   - All 1888 logins with one bit of the device-info reply set (bytes 0..235): with a
     random 392-byte, a random 64-byte and an 0x41 reply the SDK still writes 508 zero
     bytes and sends the same command. One login (byte 73, bit 6) is refused by the SDK.
   - Reply statuses other than 1 give errors: 0 -> 9, 2 and 4 -> 2, 3 -> 1, 5 -> 13. The
     others are the same as status 1.
   - It stays `degenerate_empty_reply`.
3. **GET_JPEG_CAPTURE_CFG_V40: index lists with a running write position**
   (`cumlists`, `cumulative_lists`).
   - The 48 wire bitmaps of 128 bits (wire 32 + 16 i) become LE32 index lists, from 1,
     lowest bit first, one 2048-byte region per bitmap at 36 + 2084 i. All regions are
     first filled with 0xFF.
   - The SDK then writes each list from its region's start plus 4 bytes per index already
     written in its group. Lists 0..31 form one group and 32..47 another; the groups are
     measured with one bit in two consecutive bitmaps.
   - A list can therefore run into the regions after it. The 166 cells the learner could
     not map, and its table cells in the gaps and at the end, were such indices.
   - With dense bitmaps the SDK writes past the 102160-byte structure, into the caller's
     memory. The native view refuses those replies, and a later call of the SDK can come
     out different after one of them.
   - Wire 800 and 860 stay plain copies (structure 100068 and 100128).
   - The capture adds seeds 4..9 when `cumlists` appears. The row is now `verified`:
     seeds 2..7 and 9 are byte-identical; seeds 1 and 8 and the all-0xFF reply are refused
     natively. The fixture test expects that refusal.
   - The capture took about an hour (`--item-timeout 6600`).
4. **SET_JPEG_CAPTURE_CFG_V40 against the GET views** (`paired_index_lists`, `ilist`
   with `first`).
   - The SDK GET views of eight replies, sent back through the SET, showed that the 48
     wire bitmaps at 36 + 16 i are rebuilt from the lists. The checks so far had used
     random structures, which never hold a small index, so these bytes looked constant.
   - The SET reads each list from its region's start, without the GET's running position.
     Index v from 1 to 128 sets bit v - 1. 0, values above 128 and 0xFFFFFFFE are
     skipped, 0xFFFFFFFF ends the list, and at most 512 indices are read.
   - So a GET then SET round trip is not an identity on the SDK either: the GET shifts the
     lists and the SET reads them unshifted.
   - Measured per region on the zero structure (bit 0, width, capacity, terminator). 48
     regions answer.
   - `view_seeds`: the SET checks now take the SDK views of the first four seeds the GET
     view accepts (0, 2, 3, 4), not of 0..3. The generate-time cross-check uses the first.
   - Recaptured: `verified` on the four GET views and on the 7 synthetic structures, 11 of
     11. The 8 SDK views of seeds 1..8, sent through the SET, are also byte-identical.

## Nineteenth pass (2026-12-01, same bench, black-box only)

Merged refs/heads/sdk-copertura-completa (913846c) first. Thirteen long-connection,
streaming and recording rows were given to the maintenance and preview sessions and were
not touched.

1. **User fields XOR 73 8B 55 44** (`xor`, `xor_fields`).
   - In SET_USER_RIGHT_CFG and in the 80-byte condition of GET_USER_RIGHT_CFG, the learner
     had split wire bytes 4..35 into OR-ed bits plus the constant word 0x738B5544.
   - Fitted byte by byte on four random inputs and all-0xFF: wire 4 + i = source byte i XOR
     the cycle 73 8B 55 44, for the dwSize word and the 32-byte user field. This is the
     constant the maintenance session measured on the login users and passwords.
   - The capture now runs this fit on every SET, GET view and condition still left
     mismatching (`xor_fields`): two more random inputs, at least four deciding.
   - SET_USER_RIGHT_CFG: `verified` (11 checks; its maintenance coverage also compares it).
   - GET_USER_RIGHT_CFG: verified on the bench, condition and reply view. It is left out
     of this file because the maintenance coverage still lists it as `not_done` and the
     cross-file test refuses the clash. The verified row went to the coordinator.
2. **Refused sizes with 0x41 structures** (dwSize in the first word; conditions none,
   4-byte channel, 76 bytes filled or zero, 44 and 80 bytes filled; 4..8192 bytes on
   SetDVRConfig and SetDeviceConfig, 4..1024 on the GETs).
   - GBT28181_ALARMINCFG, ROI_DETECT, SINGLE_SECURITY_QUESTION_CFG, TEST_DEVMODULE,
     USERCFG_V52, AUTOFOCUS_TEST, ENISSUED_DATADEL, TRANS_TYPE and VIDEO_EFFECT (GET and
     SET where both exist): no request. Every "hit" was the bench keep-alive packet
     (command 0x10200), not the identifier. It arrives a few minutes into a session at
     whatever size is being tried; about 20 such hits over 15 identifiers, none repeatable.
   - These rows keep `refused_all_shapes`.
   - SET_CCDPARAMCFG_EX sends three requests with different commands for one structure
     (0x113008 first, 492 bytes, as already recorded: `no_single_request`). The codec has
     no multi-request form.
   - GET_CCDPARAMCFG_EX and GET_ISP_CAMERAPARAMCFG: replies of 4..496 bytes filled with
     0x41 or zero, under seven size-word forms (none, BE32, BE16, BE32 - 4, BE16 - 4,
     LE32, LE32 - 4): error 6 on all 6902. They stay `reply_shape_not_found`.

## Twentieth pass (2026-12-01, same bench, black-box only)

Merged refs/heads/sdk-copertura-completa (67ea910) first.

1. **SETs sent in parts** (`parts` in the SET layout, `part_requests`, `request_parts`,
   `part_failures`). SET_CCDPARAMCFG_EX sends three requests for one 492-byte structure.
   - The three requests, on channels 1 and 2:

     | Part | Command | Family | Tail | Header channel |
     | --- | --- | --- | --- | --- |
     | 1 | 0x113008 | 0x63000002 | 16 bytes | 1 |
     | 2 | 0x113208 | 0x63000002 | 136 bytes | 1 |
     | 3 | 0x111095 | 0x63000102 | 152 bytes | the requested channel |

   - The serialized body is the three tails one after the other, learned as one 304-byte
     map. `verified`, 7 of 7 checks, nothing unmapped. The generate-time cross-check
     rebuilds all three requests on channels 1 and 2.
   - Measured on the bench, one part at a time answered with status 0, 2 or 13:
     - the SDK sends the parts one by one and stops at the first one refused with status
       0 or 2 (errors 9 and 2);
     - status 13 on part 1 or 2 is passed over: the next parts are sent and the call
       succeeds (`skip_unsupported`);
     - status 13 on part 3 fails with error 23.
   - The native write sends each part on its own connection. It goes on only after an
     acknowledgement or a passed-over 13, never retries, and reports `CommandUncertain`
     when a part fails after an earlier one was written.
   - Guard page, zero and 0x41 structures: only exactly 492 bytes is accepted (488 and 496
     give error 17), and 492 bytes right before the guard page do not fault. The dvr
     extent measurement now accepts several requests.
   - Loopback test: all acknowledged, 13 on the first part (three parts sent), 13 on the
     last (refused), status 0 on the second (two parts sent, refused).
2. **Other SETs in parts among the `not_done` rows:** none. No row recorded more than
   one request. The rows without a single request (DOME_MOVEMENT_PARAM and TEST_COMMAND
   here; EZVIZ_ACCESS_CFG and FACE_DETECT belong to other families) send none.
   - DOME_MOVEMENT_PARAM and TEST_COMMAND with 0x41 structures (dwSize; conditions none,
     4, 44, 76 and 80 bytes; 4..8192 bytes, keep-alive packets left out): no request either.
3. **Coverage rows edited by other sessions** (`keep_foreign_rows`, `HANDED_OVER`).
   - The sessions that took over rows of this file now edit their entries: notes appended
     to a `blocker`, or the module and status of a row another module compared.
   - `generate` keeps those entries as they are on disk: rows handed over, rows whose
     module is not this codec, and open rows whose blocker on disk extends the generated
     one. After merging a3eace4, regenerating reproduces the merged file byte for byte.
4. **`xor_fields` on the user rows of this file.** These are maintenance-family rows; the
   maintenance coverage already compares them in `fn_maintenance_getset.json`, so closing
   them here causes no clash.
   - SET_PRIVILEGE_PASSWORD: wire 8..39 = structure 8..39 XOR 73 8B 55 44. `verified`.
     The first batch run had missed it because a lost request (the bench keep-alive in a
     long session) left fewer than four deciding inputs; `xor_fields` now retries a lost
     request once (`retrying`).
   - GET_USERCFG_V30: 32 'xor' fields in the view (user names and passwords of each
     record). `verified`.
   - SET_USERCFG and SET_USERCFG_EX: they need no XOR. Their remaining cells are one byte
     per 64-byte user record. SET_USERCFG wire 55 = 0xF8 | (structure byte 52 & 7),
     measured over all 256 values.
     - `single_source_tables` (new) turns the cells fed by one byte, with the same table on
       two random inputs, into 't' segments: 4 of 17 and 1 of 16.
     - The others depend on more than one byte, so the rows stay `serialize_mismatch`.
   - GET_USERCFG_V40, V50 and V51 (about 20 KB each) did not finish within 3600 s per row
     (two timeouts and one capture error). Their earlier rows (`view_mismatch`) were kept.

## Twenty-first pass (2026-12-01, same bench, black-box only)

Merged refs/heads/sdk-copertura-completa (2a9162d) first. The six rows the preview session
took over in its round 24 are now in `HANDED_OVER`, and so is GET_CLOUDSTORAGE_CFG, which
the maintenance session compares "without data" (508 zero bytes for every accepted
reply). Its row in this file now carries the maintenance entry: status, module
`camera_native_fn_getset`, evidence and blocker, with a pointer to
docs/coverage/fn_maintenance_getset.json.

1. **SET_USERCFG and SET_USERCFG_EX: rights words** (`orsh`, `or_shift_words`).
   - The cells left open were the lowest byte of one BE32 word per user record (16
     records of 328 bytes).
   - Measured on the zero structure with one LE32 entry at a time set to 1: the word is
     the OR of LE32 entries shifted left by their bit. Entries 0..11 of one array give bits
     0..11 and entries 32..51 of the next give bits 12..31. Values above 1 spill into the
     next bits, as on the SDK: [1, 2] gives 5, [2, 3] gives 6, [1, 0, 3] gives 13.
   - Random structures saturate the word, so the learner had kept constants and the single
     byte tables of the twentieth pass were only right on them.
   - The capture now finds the entries and shifts of every word holding an unmapped cell.
     With 16 'orsh' words nothing is unmapped, and zero, random, all-0xFF and sparse
     structures (small values in 30% of the entries) are byte-identical.
   - The rows stay `serialize_mismatch` because of the SDK's user-name check:
     - the text inputs are refused with error 79: every record gets the same name;
     - two records with the same NUL-terminated name are refused, two empty names pass;
     - the names are compared as C strings read up to the NUL, so a 32-byte name with no
       NUL runs on into the following field, and two such copies followed by different
       bytes pass;
     - with 0x41 everywhere the SDK reads past the structure (fault at the guard page,
       even at the exact size).
   - The native encoder does not model that check yet.
2. **GET_USERCFG_V40, V50 and V51** (536584, 536584 and 632584 bytes).
   - What took the time was not the size of the reply. It was the affine float search run
     on 22116 unknown cells (cells x divisors x wire offsets) and the candidate search of
     `xor_fields`.
   - The affine search now runs only below 2048 unknown cells (`AFFINE_LIMIT`; the indexed
     float search stays).
   - `xor_fields` first indexes the sources by the XOR of two inputs.
   - The three captures together, in parallel, now take about half an hour. No resumable
     split was needed.
   - `split_lists` (new): the learner had made one index list per 16384-byte user region.
     Bit 0 of each wire byte on a zero body shows 8 lists of 2048 bytes per user, each from
     its own 64-bit bitmap 16 wire bytes apart, with no running position between them.
   - All three are `verified`: 32 'xor' fields (user names and passwords) and 256 lists
     each, 4 of 4 checks. The maintenance coverage already compares them, so there is no
     clash.
3. **The guard page on the open "map did not match" rows.**
   - SET_CONNECT_POS_CFG and SET_OPERATION_TIME_CFG accept only their exact size, with
     zero and 0x41 structures, and read nothing past it.
   - SET_USERCFG and SET_USERCFG_EX: the same with zero structures; with 0x41 see above.
   - GET_DEVICECFG_V50 and GET_STREAM_DST_COMPRESSIONINFO write exactly their size with
     the default, a random and an 0x41 reply. GET_CERT accepts only an exactly
     1312-byte output, and writes nothing past it.
   - The `vca_analytics` rows and the rows handed over were left alone.

## Fixes after the read-only physical check (2026-11-28)

The main session's read-only check on the C90 / C6N found three replies the camera sent and
the SDK accepted but the native reader refused. Re-measured on the bench:

1. **Longest accepted length** (GET_SECURITYMODE): the SDK accepts every reply length 1..24
   (error 43 above) and reads the structure from 24 bytes; the boundary search had stopped
   at the shortest accepted length (1, a constant view). `search_size` now finds the longest
   accepted length below the error-43 boundary (`how: boundary_longest`); re-captured:
   SECURITYMODE (24 bytes) and ECCENTRIC_CORRECT_STATE (140) compared. SUBBOARD_INFO keeps
   its 1-byte row (the physical check tool lists it): at its longest accepted length, 1888
   bytes, the view was not reproduced, so a longer camera reply is still refused (open).
2. **Size-word rule** (`header_rule`, `remeasure` command): the camera's GET_ALARMSOUNDMODE
   reply does not carry its length in the first word; the SDK accepts any nonzero word
   there with the same structure and refuses 0. Measured for every verified GET with
   words 0, 1, 0x5A5A5A5A, 0xFFFFFFFF, 0x80000000: 15 rows `nonzero` (the native reader
   accepts any nonzero word), 68 `equal` (any other word refused), 30 not modelled (the
   SDK compares the word to thresholds or uses it as data: the native reader keeps the
   strict check); without a size word, 21 rows `lead_nonzero` (a zero first DWORD is
   refused, as for SECURITYMODE).
3. **Status of an empty reply** (`STATUS_ERRORS`): GetDVRConfig and GetSTDConfig map the
   device status of an empty reply to the same SDK error on every identifier tried
   (statuses 0..64, 100, 255, 1000); `read` and `read_xml` now raise that `sdk_error`
   (status 14 -> 11, as GET_CLOUD_URL_CAP / GET_CLOUD_CFG_CAP gave on the camera).

The camera bytes of these replies were not kept by the check (only size and status): the
tests use synthetic bodies of the measured shape.

**Still open, measured**: GET_SNMPCFG_V30 - the SDK sends 0x1110d7 instead of 0x1110d5 when
byte 64 of the login device information (second login reply, after the 16-byte header) is
nonzero; the bench's synthetic login leaves it zero. Of the 170 dvr GETs of the journal only
SNMPCFG_V30 changes its request word with that byte set. The native request always uses
0x1110d5: following the camera needs that login byte from the session and a capture of the
0x1110d7 form (not done). GET_GBT28181_SERVICE_CFG (tunnel without `GET /ISAPI/`) was not
investigated.

## Eighth pass: priority-1 families (2026-11-28, same bench, black-box only)

Only the families of the owner's cameras (alarm, config, playback, preview, ptz, audio).

1. **Flag-byte pair lists** (`flag_pair_lists`, segment kind `fpair`): GET_ALARMINCFG_V40
   turns 64-byte flag arrays into a LE32 count and (index + 1, byte of a second 64-byte
   array) pairs, ascending, then 0xFFFFFFFF pairs. Only the flag value 1 counts (swept
   0..255). With its two bitmap lists (seventh pass) GET_ALARMINCFG_V40 is now compared
   (five lists, 31 920-byte structure). SET_ALARMINCFG_V40 now sends its request with that
   structure, but the list -> bitmap direction is not learned (`pattern_rejected`).
2. **Decimal slots in the request** (`cond_decimal`, layout key `decimal`):
   GET_ALARMIN_PARAM_LIST and GET_ALARMIN_PARAM_LIST_V50 write eight zone ids, each the
   concatenation of `%04u` of eight LE32 words of the condition (bytes 4..259; bytes
   260..515 are ignored). Compared for words 0..9999; a larger word makes the SDK overrun its
   32-character field (the process is killed), so the native request refuses it.
3. **Implemented identifiers compared** (`capture --also-implemented
   config,ptz,audio,preview,playback`): the 61 priority-1 GET/SET identifiers that other
   modules implemented without an SDK comparison were captured like the others: 55
   `sdk_compared` (47 binary, 8 PTZ GETs in XML mode), 6 `serialize_mismatch`. A
   generate-time cross-check fix (1..3-byte structure extents are rebuilt without a dwSize
   word, as the capture sent them) keeps SET_AUDIO_INPUT, SET_POE_CFG and SET_VCA_DETION_CFG
   compared.
4. **Unions** (`gated_regions`, segment kinds `gate` and `union`): GET_PLAY_INFO fills
   bytes 8..44 only when wire byte 4 is 1, 2 or 3, each value with its own mapping (2 and
   3 also change later bytes). One whole view is learned per value with the selector held,
   each arm checked on three random bodies with the selector at its value (recorded as
   `unionarm:<byte>:<value>:<seed>` checks); other values keep the learned view. Compared.
   (A single opening value would give a `gate`: cells zero unless the byte holds it.)
5. **Longer string fields** (`extend_strings`): a string field followed by cells the
   patterns left unmapped, which copy the next bytes only while no NUL came first, is
   extended over them and kept only if every check matches. SET_SOCKS_CFG is compared this
   way (string at 168, 95 bytes). SET_PICCFG_V40 ended in a 1200 s timeout with the extra
   passes; its earlier `serialize_mismatch` row is kept (last 20 wire bytes vary on random
   structures).
6. **Measured, not mapped**: ALARMIN_STATUS / ALARMOUT_STATUS (dwCount 0xFFFFFFFF) ignore the reply to their first
   request (0x11000) and accept only an empty reply to the second (any other length 1..2048
   gives error 6); ALARM_LINKAGE_CFG keeps error 6 at its boundary length whatever single
   byte changes.

## Seventh pass, GET/SET round (2026-11-28, same bench, black-box only)

1. **Bitmap -> channel lists** (`bitmap_lists`, segment kinds `blist`, `blist1`,
   `blistn`, `blistn1`): with an all-zero body the structure holds 0xFFFFFFFF entries
   (after a LE32 0 count for `blist*`, without it for `blistn*`); setting bit 0 of one body
   byte alone gives one entry `8 * (byte - origin)` (or that plus 1: channel numbers from
   1). The SDK writes the indices of the set bits, lowest bit of each byte first, as LE32
   in ascending order, then 0xFFFFFFFF. Compared: GET_EXCEPTIONCFG_V40 (six 96-bit
   bitmaps, 530 824-byte structure). GET_ALARMINCFG_V40 now matches on its two bitmap lists
   but also turns byte-flag arrays into lists of (number, 0) pairs: not modelled.
2. **Byte tables** (`byte_tables`): an output byte copied from one input byte except for
   some values (SET_RECORDCFG writes 9 for 6) becomes a 256-entry table when two bases give
   the same sweep. (SET_RECORDCFG is already covered by another module.)
3. **Channel inside a constant request block** (`tail_at`): GET_VCA_DETION_CFG_V40 sends an
   80-byte block with the channel as BE32 at offset 8 (checked for channels 1, 2, 13).
   Its 1472-byte reply ends with a BE32 status that the SDK returns as its error code;
   with status 0 the SDK reads lengths from the body and faults on random or all-0xFF
   content: still `reply_shape_not_found`.
4. **Measured but not mappable**: GET_FIELD_DETECTION / GET_DEFOCUSPARAM return TRUE with
   lpBytesReturned 0 and nothing written for every reply of 0..364 bytes (43 above), with
   every header form and output size tried: no structure to compare
   (`degenerate_empty_reply`). The `dwCount 0xFFFFFFFF` list GETs (ALARMIN_STATUS,
   ALARMOUT_STATUS, ...) send a 0x11000 request before the command itself: two exchanges,
   not measured. The `reply_shape_not_found` rows do not carry the trailing-status word of
   item 3 (all-0xFF bodies at the boundary length still give error 6).

## Seventh pass: the silent long connections (2026-11-28, same bench, black-box only)

The SDK's own log (`NET_DVR_SetLogToFile`, an observable output of the original DLL)
explained the silence: for these identifiers the SDK runs the session in **GetNext mode
whatever callback the caller passes** (`CLongConfigSession::ProcessDataWithGetNext`), and
it rejected our items (`data error`, `struct number is larger than 128`). The callback is
never called (except the generic failure on a closed connection); the data come from
`NET_DVR_GetNextRemoteConfig`. Measured, black-box:

1. Same device side as the callback identifiers: ACK (16, 1, 1, 0), 1001 data blocks with
   a BE32 count (more than 128 refused) and the items, 1000 end block (BE32 0); the SDK
   acknowledges 0x2000 / 0x2001 as before. GetNext returns 1000 for each structure, 1001
   while waiting, 1002 after the end block, 1003 after a 1002 block or an unknown kind.
2. **Validated leading bytes**: an all-zero, all-0xFF or random item is refused because the
   SDK checks the first bytes of the item - for example a BE32 equal to the structure size
   (IPV6_LIST: 00 00 00 88 = 136) or a BE16 (HISTORY_VALUE, FC: 00 54 = 84). The capture
   (`getnext_base`) sweeps each of the first 64 bytes of three backgrounds 0..255, 256
   candidates per session, and finds the accepted one by bisection on the queued byte
   count; the rest of the survey (item length, acceptance tables, view, checks) is the
   callback one with GetNext as the reader.
3. **GetNext copies from a byte queue**: dwOutBuffSize below the queued bytes copies that
   many and advances (1 byte per call drains the queue: that is how the structure size is
   measured), above them it waits; the capture reads with dwOutBuffSize = structure size.
4. **End block timing**: an end block that reaches the SDK while it is still queueing
   earlier blocks (from about 16 KiB sent back to back) ends the session with 1003; the
   capture pauses before the end block in proportion to the bytes sent. A real device
   sends the end after the data; the native reader does not depend on timing.
5. **Several items per block**: records of the structure size (the item, then bytes the
   SDK ignores - random in the checks), counts 2, 3, 5 and 128 accepted, 129 refused.
   Measured for IPV6_LIST, HISTORY_VALUE, ALL_REMOTECONTROLLER_LIST, SCHEDULE_INFO and
   RECORD_SEGMENT_CFG (`item_stride`, `max_count` in the layout); for FC and
   WIFI_CLIENT_LIST_INFO the padding changed the structures, so the native reader accepts
   one item per block only.

Compared now (`docs/coverage/bulk_remote.json`, delivery `getnext`): IPV6_LIST,
HISTORY_VALUE, FC, ALL_REMOTECONTROLLER_LIST, SCHEDULE_INFO, RECORD_SEGMENT_CFG,
WIFI_CLIENT_LIST_INFO. Still not done:

* HEATMAP_RESULT: GetNext mode too, but the item carries a picture length and the heat
  map's line and column counts (`ProcessHeatMapInfo Receive data error ... HeatMapPicLen,
  ArrayLine, ArrayColumn` in the SDK log): a variable-length item; random lengths crash
  the SDK (`sdk_crashed`). Not mapped.
* GOP_INFO (callback) and VQD_DIAGNOSE_INFO (GetNext) use block kinds 27 (data) and 26
  (end) with dedicated converters (`ProcessGopRetInfo`, `ProcessVQDDiagnoseInfo Convert
  data error`, VQD: count up to 64); the session ends at the first refused item, so
  candidates cannot be batched. GOP_INFO accepted no random item of 1..4096 bytes (count
  1); VQD_DIAGNOSE_INFO neither (the scan completed on 2026-11-30 with 0.5 s per GetNext
  session). Not mapped
  (`status_semantics_unclear`).
* WORK_STATUS_V50: compared since the tenth pass (delivery `reply`, below).

## Sixth pass (2026-11-27, same bench, black-box only)

1. **GetSTDConfig in XML mode for list GETs**: an exact-size scan of Get/SetSTDConfig
   (condition 0..1024 x size 4..16 KiB, byDataType 0 and 1) over the 32 identifiers every
   other shape refused found 5 GETs (ALARMLIST, SNAP_RECORD, FACE_RECORD, FACE_DATABASE,
   BLOCKLIST_GROUP_INFO) that the SDK sends only with byDataType 1 and a small dwOutSize
   (up to 64 accepted, 1024 refused). The XML-mode probe now runs for GETs too, with
   dwOutSize 64 KiB and 0; the five are compared in XML mode (request template, reply
   passthrough). No SET of the 32 sent a request in either mode.
2. **Request lines without CRLF**: some XML-mode requests (`.../capabilities`) end
   without `\r\n`; the tunnel parser required it. Now compared: CLOUD_CFG_CAP,
   CLOUD_URL_CAP, SEARCH_LOG_CAPABILITIES, BLOCKLIST_ALARM_INFO.
3. **Text slots from the condition** (`cond_text`): XML-mode GETs whose URL carries string
   fields of the condition structure. Each condition byte set alone to 'C' either changes
   nothing or inserts one 'C' (start of a NUL-terminated string); the slot length is the
   longest run inserted; each byte value 1..255 is tried between 'A' and 'B' to record
   which ones the SDK copies verbatim (space is percent-encoded in RECOMMEN_VERSION, for
   example); checked on random alphanumeric and random verbatim strings. The native
   request (`std_request(..., cond=...)`, `read_xml(..., cond=...)`) refuses a field
   without NUL or with a byte outside the measured set. Compared: BACKGROUND_PIC_CFG
   (picID), FILE_INFO_BY_ID, RECOMMEN_VERSION (firmwareCode and version).
4. **Long connections that stay silent**: device blocks of kinds 0x2000..0x2003 (the SDK's
   own acknowledgement kinds) fail the handle (1003); 1001 data blocks with zero or random
   items, with dwOutBuffSize of GetNextRemoteConfig swept 4..2048, never returned 1000.
   No separate callback registration or `...Ex` variant exists among the DLL exports.
   Solved in the seventh pass (GetNext mode, below).
5. **Crash retry with zero bodies**: a capture child that dies with a Windows exception
   is run once more with all-zero reply bodies in the size search (`--zero-bodies`). It
   stops GET_ALARM_RELATE from crashing, but zero bodies are then accepted at every length
   (shape undetermined).

## Fifth pass: the identifiers that crashed the SDK (2026-11-27)

The 25 `sdk_crashed` / `sdk_timeout` rows were re-run under `faulthandler` to see which
call failed. Most were not SDK crashes:

1. **Capture exceptions (exit code 1, 17 rows)**: for many SETs the SDK does not check
   dwInBufferSize (`tools/config_sdk_capture.py` recorded a first accepted size of 1), and
   the capture took "1" as the structure size. Now (`set_extent`) the structure is the
   number of input bytes SetDVRConfig actually reads: shortest prefix of a random 64 KiB
   structure after which other random bytes no longer change the request (binary search,
   confirmed with a third tail and one byte less). Compared this way: SET_TIMECORRECT (24
   bytes), SET_ALARMIN_PARAM_V50 (759), SET_NETWORK_BONDING (956); plus SET_PINCMD,
   SET_SNAPINFO_CFG_V40, SET_FORENSICS_MODE, SET_SECURITY_CFG (behind
   `_allow_secret_bytes`), SET_VQD_EVENT_RULE once the size was no longer 1. The users
   V40/V50/V51 SETs turn out to be GetDeviceStatus requests; others stay
   `serialize_mismatch` / `pattern_rejected`.
2. **Output buffer overrun (heap corruption 0xC0000374)**: GetDVRConfig of USERCFG_V40 writes
   about 536 KB whatever dwOutBufferSize says; the bench's 64 KiB buffer was overrun.
   Output buffers are now 4 MiB (`OUT_BUFFER`), and condition buffers carry 64 KiB of
   undeclared padding. USERCFG_V40/V50/V51, EXCEPTIONCFG_V40 and JPEG_CAPTURE_CFG_V40 no
   longer crash; they stay `view_mismatch` / `degenerate_empty_reply` (user lists and
   bitmap-to-channel-list conversions not modelled). Callers of the original SDK must give
   these calls a buffer of the real structure size: the SDK does not respect a smaller one.
3. Still crashing: see the `sdk_crashed` row of the table above.

## Long connections (NET_DVR_StartRemoteConfig, 2026-11-27)

`tools/bulk_remote_capture.py` measured the long-connection protocol on the same bench
(black-box, synthetic data, loopback only) and then each GET classified
`remote_config_request` above.

**Protocol** (the same on every identifier that produced callbacks):

1. StartRemoteConfig opens a new connection and sends one request (wire command and
   family of the identifier, tail serialized from the start structure, dwSize first).
   It accepts the 16-byte ACK (16, 1, 1, 0); a status-13 reply gives SDK error 23.
2. The device then sends blocks with an 8-byte header: BE32 size including the header,
   BE32 kind. **The kind is a status code**: 1001 = data, payload BE32 count + items;
   1000 = success / end, payload BE32 0 (with a 512-byte payload the SDK also ended for
   a first word up to 128 and waited for more bytes above: it reads that word as a count
   of DWORDs; the native reader accepts only 0); 1002 = failed. In callback mode every other kind (0..1199 and a few
   larger values tried) fails the handle at once (status callback 1002). The block
   kinds 25/27/26 of the microSD search are not used here.
3. In callback mode (`fRemoteConfigCallback`) each item arrives as one data callback
   (type 2) holding the SDK structure, the end as a status callback (type 0, value 1000),
   a 1002 block as status 1002. In polling mode (no callback),
   `NET_DVR_GetNextRemoteConfig` returned 1001 ("need wait") for the same blocks for as
   long as we polled, 1002 after a 1000 block and 1003 when the peer closed the
   connection: no item was ever returned that way for the callback identifiers (their
   log says `m_fnNewCallback is NULL`). The GetNext-mode identifiers are the opposite
   case: see the seventh pass above.
4. The SDK validates some item bytes: an item it rejects produces no data callback (and,
   for a second item in the same block, a failure). `SendRemoteConfig` sent an 8-byte
   block (size 8, kind 0) for every data type and size tried: the SET direction is not
   reproduced.

**Per identifier**: start request (patterns, random, all-0xFF and zero start structures);
item length = shortest length after which two different random tails give the same
structure; validated item bytes (each byte set to 0, 0xFF and a flipped value, then the
rejected ones swept 0..255: acceptance table, and the structure cells that follow such a
byte as a 256-entry table); item -> structure view from index patterns with the
validated bytes held, checked on three random items, all-0xFF, and the validated bytes at
other accepted values; two items in two blocks, and two items back to back in one block
(`multi_item_block`, measured for the three progress identifiers only).

**Result** (`docs/coverage/bulk_remote.json`): 18 of 30 GETs `sdk_compared`, plus GET_WORK_STATUS (eleventh pass) - callback
mode: CONNECT_LIST, FAILED_FACE_INFO, PTZLOCKINFO, ONLINEUSER_INFO, COURSE_LIST,
STATISTIC_DATA_LIST, SCHEDULE_PUBLISH_PROGRESS, PUBLISH_UPGRADE_PROGRESS,
INSERTPLAY_PROGRESS, RING_LIST; GetNext mode (seventh pass): IPV6_LIST, HISTORY_VALUE, FC,
ALL_REMOTECONTROLLER_LIST, SCHEDULE_INFO, RECORD_SEGMENT_CFG, WIFI_CLIENT_LIST_INFO;
structure in the start reply (tenth pass): WORK_STATUS_V50. Not done: 2
`status_semantics_unclear` (GOP_INFO and VQD_DIAGNOSE_INFO: kinds 26/27 with dedicated
converters), 4 `item_length_unclear`
(structure depends on every byte up to 4096: variable-length items such as FORM_DATA,
THUMBNAILS, FIGURE), 2 `struct_too_large` (FACE_AND_TEMPLATE, NOTICE_VIDEO_DATA:
structures of several MB), 1 `no_item_accepted`, 1 `start_pattern_rejected` (GET_FACE),
2 `sdk_crashed` (ALARM_INFO; HEATMAP_RESULT: variable-length heat-map item).

```python
import camera_native_bulk_remote as remote
items = remote.read_list(session, 433)                      # SDK structures, one per item
items = remote.read_list(session, 3762, start_bytes, _allow_secret_bytes=True)
```

One start request, never retried; the ACK, the block kinds, the item length and the
validated byte values must be the measured ones, otherwise `BulkConfigError` (nothing is
guessed). Re-run: `python tools/bulk_remote_capture.py capture --sdk-dir <SDK> --bulk-journal
<bulk journal> --journal <dir outside the repo> --jobs 6`, then `generate --journal <dir>`.

## Re-running

```
python tools/bulk_config_capture.py capture --sdk-dir <SDK copy outside the repo> --journal <dir outside the repo> --jobs 6 [--redo] [--only N,...]
python tools/bulk_config_std_struct.py capture --sdk-dir <same> --journal <same dir> --jobs 3
python tools/bulk_config_capture.py generate --journal <same dir>
python -W ignore -m unittest test_native_bulk_config
```

A full capture of the 803 identifiers took about 25 minutes with six parallel children;
the second pass over the remaining ones about an hour (the exact-size scans).
`capture` exits with status 3 when the SDK refuses the bench login (nothing written);
`--sdk-log-dir` is forwarded to every child; `generate` exits with status 4 and writes
nothing when the journal does not cover every target (`--allow-partial` overrides), and
replaces the layouts, fixture and coverage only after all three were written to
temporary files.

## Physical procedure (prepared, NOT run)

Read-only, one camera at a time, only after the owner's go-ahead and never during a write
test: for each `sdk_compared` GET that the camera declares (ability XML), call
`bulk.read(session, number, 1)` (or `bulk.read_xml`) and the SDK `NET_DVR_GetDVRConfig` /
`NET_DVR_GetSTDConfig` (byDataType 1) on the same session state and compare bytes; a
camera refusal must give the same SDK error on both paths. No SET may be sent.
