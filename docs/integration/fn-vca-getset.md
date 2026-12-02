<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# VCA analytics and face database GET/SET identifiers left by the bulk codec (HCNetSDK V6.1.9.4)

Round 11 (2026-11-30). These are the 25 identifiers of the `vca_analytics` and `face_db` families
that the bulk codec (`docs/integration/bulk-config.md`) left `not_done`. Status per name:
`docs/coverage/fn_vca_getset.json`; the inventory merge keeps the stronger of the two statuses.
**Loopback bench only, synthetic data, no camera contacted**; production does not use these
modules.

## Files

| File | Content |
| --- | --- |
| `camera_native_fn_vca_getset.py` | `read` / `write` / `sdk_view` / `wire_body` over this block's measured rows (the conversions and guards of `camera_native_fn_getset`); `read_remote` (long-connection GETs, `REMOTES`) and `read_records` (face library and heat map, `RECORDS`), `write_record` (SET_FACE_AND_TEMPLATE) |
| `camera_native_fn_vca_getset_layouts.py` | GENERATED (`tools/fn_vca_getset_capture.py generate`): verified rows only |
| `tools/fn_vca_getset_capture.py` | owner-run capture: the `tools/fn_getset_capture.py` pipeline with this block's targets, plus per-identifier cases |
| `test_fn_vca_getset_sdk_fixtures.json` | SDK digests of every check input and the SDK request of each row |
| `test_native_fn_vca_getset.py` | rebuilds the check inputs from their labels and compares the native output with the digests |

## What was found

- **GET_CALIBRATION is a union chosen by wire byte 5, the calibration type.** Types 1..6 each fill
  the structure from byte 8 with their own map; every other value leaves it zero. The bulk
  survey's random bodies almost never hit 1..6, so its view kept 12 unexplained cells.
  - Types 1..4 and 6 are learned by the bulk learner (index patterns, then the float and bit
    second pass, reused read-only) with byte 5 held: WORD thousandths become float32 (`f16`,
    `g32`), plus bits and copies.
  - Type 5: the BE32 at 8 is copied. The BE32 words at 12 and 16 become float32 `v / 1000 - 360`,
    computed in double on the unsigned value (`deg360`, exact on 342 values). The 12 bytes are all
    zero when either angle word is 0 (`gate_nz`).
  - Codec kind `vunion`: a wire byte selects a whole view.
  - Checks: 48 inputs (every type 0..8, 100, 255 with random and small-value bodies, type 5 edges)
    and three logins.
- **SET_CALIBRATION: the same union on structure byte 5.** The request is 0x100080 (BE32 channel,
  then the 260-byte body). The arms are learned by the bulk learner with byte 5 held; its float
  kinds are replaced by the SDK's rules:
  - `milli16`: float → WORD thousandths. This is the rule of `camera_native_devfam_vca._milli`,
    but with the integer conversion through 64 bits. Checked on 78 values: from |x| ≥ 214,825
    `_milli` cuts the digit (238616.64 → 64, the SDK sends 65), and from |x| · 1000 ≥ 2³¹ it gives
    0 where the SDK keeps the low 16 bits;
  - `rect16`: x, y, w, h → four such WORDs, all zero when w or h is negative or above 65.535. Each
    rectangle is judged on its own, and a group of four floats becomes a rectangle only where the
    SDK zeroes it;
  - `milli32`: float → BE32 thousandths, the same rounding with no 6553 limit, measured on 37
    values: `(int64(x·10000) − 10w) mod 2³² ≥ 5`;
  - type 5 sends its angles as `milli32(x + 360)`;
  - two BE32 words of type 2 that the index patterns could not reveal are found by trying the
    free float fields.

  Checks: 60 inputs (every type 0..8, 100, 255 with random bytes, floats −3..3, floats 0..60 and
  small values; type 5 angles at the edges, NaN, infinities). Bit 7 of login byte 86: same tail
  (6 logins).
- **SET_RULECFG_V42 (verified)** is not the inverse of GET_RULECFG_V42.
  - SetDeviceConfig with the 16,808-byte V42 structure and an empty, non-NULL condition (NULL
    crashes the SDK) sends 0x100066 in the SetPositionRule form: a 1,916-byte tail with eight
    216-byte rules, which sit 1,040 bytes apart in the structure.
  - Read extent (round 11 ter, guard page: the structure right before a PAGE_NOACCESS page,
    dwSize set or zero): the SDK reads 16,748 bytes of it, so the last 60 bytes of the
    16,808-byte structure are never read. The bulk survey's 4-byte structure made it read past
    the buffer; the verified map never used bytes beyond 16,748.
  - The learned map plus the SetPositionRule rectangle cascade (`rects16`: from the first invalid
    rectangle every one is zero) cover names, copies, the seven 8-byte pieces and the BE32.
  - Wire bytes 176..199 of each rule are not a grid but two channel bitmaps (`listbits`):
    - list A: 64 LE32 entries from rule offset 396, only when the LE32 at 392 is not 0; value v
      sets bit v−1 of bytes 176..187, for v in 1..95 (96 sets nothing);
    - list B: 64 LE32 entries from 716, no switch; bytes 192..199, values 1..64;
    - both stop at the first 0 or 0xFFFFFFFF; other values are skipped.
  - Wire byte 7 is an SDK counter, not a structure field: 29 on the first call of a process, one
    less per call, then 1 for good (measured over 34 calls in a fresh process). It is **not
    emulated**: the codec writes 1, and the checks set that byte to 1 on the SDK side too.
  - Checks: 20 inputs (16 random/edge plus 4 with channel lists at the limits), all equal.
- **SET_AID_RULECFG and SET_AID_RULECFG_V41 (verified)** send the same request: 0x1000b4 with a
  2,508-byte body (16-byte header, eight 308-byte rules).
  - Request form:
    - 404 puts the channel in the header and as the first BE32 of the tail (family 0x63000002);
    - V41 puts it only in the tail (header channel 0, family 0x63000000). The bulk survey
      called this form unclear.
  - Neither checks dwSize or the buffer size. The SDK reads the whole structure of the matching
    GET, past the 3,540 / 5,612 bytes the bulk survey assumed, so the rows use the GET sizes:
    - 405: 3,596 bytes, rules 444 apart;
    - 5013: 5,868 bytes, rules 716 apart; the 8-byte pieces become 32-byte blocks.
  - On top of the learned map, per rule:
    - the name is a string (`z`: zero from the first NUL);
    - wire bytes 204..215 and 220..227 are bitmaps built from 96 and 64 structure bytes
      (`shlbits`): wire byte k/8 |= byte k << (k mod 8), the raw byte, not a boolean (byte 5 = 3
      gives 0x60, byte 5 = 9 gives 0x20);
    - the two rectangles at wire 40..55 follow the SetPositionRule cascade (`rects16`);
    - the other floats are thousandths (`milli16`).
  - The learner's floats with other scales (×10, ×10,000, ×1,000,000) and the fields that ran
    into a bitmap were artefacts of the bitmaps and are dropped (wire byte 219 is always 0).
  - Checks: 15 inputs each, all equal (random structures, all-0xFF, zero, NULs; three with raw
    bitmap bytes, names cut by a NUL and valid/negative/large rectangles).
  - Login gate, V41 only: with bit 3 of second login reply byte 64 set, the SDK sends 0x115036,
    another form that was not measured, so the codec refuses with `NotMeasured`.
    - Found by setting each byte of a zero login body to 0xFF (only byte 64 changes the command),
      then each bit of it.
    - With the bit clear, alone or with byte 86 bit 7, the tail is the native one (8 logins).
    - 404 is unaffected (6 logins).
- **Framed GETs (verified): TRAVERSE_PLANE_DETECTION, FIELD_DETECTION, DEFOCUSPARAM,
  SCENECHANGE_DETECTIONCFG, VQD_LOOP_DIAGNOSE_CFG.**
  - They send the inner request form: BE32 1, then the 76-byte condition with its size as BE16.
  - They accept only a reply framed the same way: BE16 (length − 4) at 0, then the structure.
    The bulk size search (size words equal to the length) never found it.
  - TRAVERSE_PLANE, FIELD and DEFOCUS answered TRUE without writing anything through
    GetDVRConfig: that was the bulk survey's "empty reply". The form that reads the reply is
    GetDeviceConfig with the 76-byte condition.
  - SCENECHANGE and VQD_LOOP accept only a dwOutBufferSize equal to the structure size.
  - Sizes (reply → structure): 1,380 → 1,440 (TRAVERSE), 1,380 → 1,696 (FIELD), 368 → 364
    (DEFOCUS), 960 → 956 (SCENECHANGE), 960 → 984 (VQD_LOOP).
  - Validated reply bytes: each byte set to 1, 0x80 and 0xFF on the zero framed body, with a full
    256-value table where one was refused. Only the frame and, for DEFOCUS, byte 2 (= 0). They
    are held in every check body and refused natively.
  - Checks: 11 bodies each, all equal; the condition serialization was learned and compared on
    random conditions.
- **SET_VCA_DETION_CFG_V40 (verified).**
  - Request form: SetDVRConfig with the whole 31,876-byte structure the GET writes (a smaller
    buffer crashes the SDK: it reads the whole structure). It sends 0x116312: an 80-byte block
    (BE32 1, the 76-byte condition, the channel as BE32 at 8; `tail_at`), then a 1,468-byte body.
  - dwSize is not checked.
  - The LE32 at 27,520 must be 0. Any other value makes the call fail without sending; it is
    refused natively.
  - Only a few areas reach the wire: 4..515, 16,708..17,027 and 31,620..31,683. They were found
    with 64-byte blocks set to 0x01.
  - Two lists of 64 LE32 entries (structure 240 and 16,756) become a BE32 count followed by the
    entries as BE32 (`fflist`):
    - the count is the index of the first 0xFFFFFFFF, 64 without one;
    - every entry from the terminator on is 0xFFFFFFFF.
    - The learner saw the count as the constant 64; delta debugging from the all-0xFF input
      narrowed it to a single LE32 equal to 0xFFFFFFFF.
  - Checks: 16 inputs, all equal, four of them with terminators at random positions. 6 logins:
    same command and tail.
- **GET_VCA_DETION_CFG_V40 (verified).**
  - Request form: GetDVRConfig with the 80-byte inner request (channel at 8). The reply is framed
    (1,472 bytes, BE16 1,468 at 0). The structure is the 31,876 bytes the SDK writes; it does not
    set lpBytesReturned.
  - Measured one length at a time on the zero framed body; then each wire byte set alone to find
    the live areas.
  - Two lists, each with a BE32 count at 240 / 568 and 80 entries in its own wire area
    (244..563 / 572..891), go to structure 240 / 16,756 (`cntlist`):
    - entries 0..63 are BE32 turned into LE32;
    - entries 64..79 are copied as they are;
    - 0xFFFFFFFF after the last entry; the counts are not stored.
    - The SDK accepts counts up to 2,155 with zero entries, reading past the list. The codec
      refuses counts above 80.
  - Three 64-byte arrays (892, 1,020, 1,084) become record lists (`nzrecords`):
    - an LE32 count of the nonzero bytes at 18,804 / 23,420 / 27,520;
    - one record (LE32 k + 1, LE32 value) per nonzero byte k, 512 records filled with 0xFF;
    - the value is the byte itself, or for the third array the byte k of 1,148.
  - The rest is learned with those areas held at zero.
  - Validated reply bytes: the frame, the high bytes of the counts, and the field at 1,468
    (0, 1, 0x27 or 0x64 in its last byte).
  - Checks: 15 bodies, all equal: counts 0, 1, 37 and 80, sparse arrays and the four values at
    1,468.
- **GET_VCA_RULE_COLOR_CFG (verified, long connection).**
  - Every Get*Config form refuses it locally (17). It runs only through
    NET_DVR_StartRemoteConfig: start command 0x1000f4, no start structure, 136-byte constant tail.
  - Protocol: the session rules of `camera_native_bulk_remote` (ACK, 1001/1000/1002 blocks).
    `read_remote` in this module imports its `start_request` and `items_of` read-only and runs
    them over this block's own `REMOTES` table. Statuses were measured with the generic survey's
    `statuses`; its capture tool was reused read-only.
  - Why the generic survey found no item: the item is framed like the framed GETs and its content
    is validated.
    - Item: 124 bytes, BE16 (length − 4) at 0.
    - Validated item bytes: 0..3 (frame, then zeros) and 20..23 (zero).
    - Structure: 128 bytes, starting with dwSize 128.
  - The data callback reports the length 0xC00080: the low 16 bits are the structure size, the
    high bits are not explained and not used.
  - Checks: 10 items, all equal; two blocks in one session are delivered in order. Several items
    in one block were not measured, so they are refused natively.
- **GET_FACE and GET_FACE_AND_TEMPLATE (verified, long connection, `read_records`).**
  - Start: NET_DVR_StartRemoteConfig, commands 0x112097 and 0x1120b5, 168-byte start structure.
    - The 32 bytes at 4 are copied and the LE32 at 36 becomes a BE32.
    - GET_FACE only: the LE32 at 40 must be 0..511; 512 and over are refused locally with 17. That
      is why the generic survey's random start structures were all refused.
    - The value sets one bit, number max(v, 1) − 1, of a 64-byte bitmap at request tail 36..99.
      The start map was learned with that word at 0; the codec adds the bitmap. Equal on 21
      values (edges and random) plus 3 refused ones.
  - Item: a 228-byte head, then the buffers from byte 232.
    - Byte 0 must be nonzero; bytes 1..3 are ignored.
    - The 32 bytes at 4 are copied.
    - BE32 lengths announce the buffers:
      - picture at 36, up to 204,800 bytes;
      - FACE_AND_TEMPLATE also has the template at 40, up to 4,096 bytes; on the wire the template
        comes first, then the picture.
    - Every other head byte is ignored. Found by setting one head byte at a time, then lengths and
      buffers at their edges.
  - Structure: 204,976 / 209,080 bytes. It holds the LE32 176 / 184 at 0, the copied bytes, each
    length as LE32 (36; 48 for the template) and an 8-byte pointer to a copy of the buffer (40;
    56), NULL for length 0. Everything after is zero.
    - The native view returns the structure with the pointer fields at 0, and the buffers by
      pointer offset.
    - The capture reads the SDK buffers through its pointers and compares the same form.
  - The SDK needs at least 228 + lengths bytes, so with 228..231 + lengths it reads past the item.
    The codec requires 232 + lengths.
  - Why the generic survey stopped:
    - the structure is over its 64 KiB limit;
    - its index-pattern items are 40 / 44 bytes, below the SDK minimum, so every byte looked
      validated;
    - an all-0xFF item of the minimum length crashed the SDK process (its lengths are 0xFFFFFFFF).
  - Checks, per identifier:
    - 12 items, all equal: random heads and buffers, zero lengths, 0xFF head, both maxima, one
      byte;
    - 3 / 4 edge items refused on both sides: byte 0 zero, each length one over its maximum, one
      byte short;
    - two blocks in one session delivered in order; statuses as the generic survey.
  - Pictures and templates are biometric data: `read_records` requires `_allow_biometric=True`.
    One item per block (several were not measured).
- **GET_VQD_DIAGNOSE_INFO (verified, long connection, `read_remote`).**
  - Start command 0x116232, no start structure.
  - Data blocks have kind 27; the end block has kind 26 (empty, BE32 0 or BE32 1: GetNext 1002).
    The 1000, 1002 and 1001 blocks do not end the session (GetNext 1003). The codec accepts 26
    empty or with BE32 0 only.
  - Item: 64 bytes.
    - BE16 64 then a zero byte, validated: the structure size.
    - Eight BE32 words from 4 become LE32; the byte at 36 is copied.
    - Structure: 64 bytes, dwSize 64.
  - Why every earlier survey saw nothing: the SDK delivers the structure through
    GetNextRemoteConfig only with an output buffer of at most 64 bytes. Smaller buffers get it in
    pieces; the 4 KiB and 64 KiB buffers used before get nothing.
  - Up to 64 items in one block (BE32 count, items back to back) are delivered in order; 65 is
    refused.
  - Checks: 10 items equal; two blocks in order; status 13 → 23.
  - `read_remote` uses the bulk long-connection item view with this spec's block kinds.
- **GET_IVMS_MASK_REGION (verified).**
  - The bulk view had 8,666 unexplained cells and its repair timed out, but the conversion is
    regular.
  - Measured one wire byte at a time on the zero body, then checked on random bodies:
    - dwSize 10,084;
    - 28 units (wire 4 + 200u → structure 4 + 360u), each LE32 360 and 4 zeros;
    - then 4 polygons per unit (48 wire → 88 structure bytes): the enable byte copied, the BE32
      point count as LE32, 10 points as BE16 x / y → float32 v / 1000 (`f16`).
    - Wire bytes 0..11 and the unit headers are ignored.
  - The pipeline's check inputs all match with this view.
- **GET_IVMS_BEHAVIORCFG (verified, union per rule).**
  - Structure head: dwSize 53,772, wire byte 4 copied, the BE16 at 8 / 10 as LE16.
  - Then 224 rules (wire 12 + 140r → structure 12 + 240r).
  - Each rule's BE32 type at +40 (copied as LE32) is a bit mask that selects the rule's union arm:
    - a single bit picks the arm of that event;
    - 0, any value with several bits, and bits without parameters give the default arm (the
      rule's fixed fields only).
    - Measured over the 32 single bits: 19 distinct views, several bits sharing one.
  - Each arm is learned on rule 0 with the type held: 140 → 240 bytes, bulk learner reused
    read-only; copies, constants and `f16` only, nothing unmapped.
  - The codec applies the selected arm to every rule (`runion`). The bulk survey learned one
    view for all rule types, hence its 6,750 unexplained cells.
  - Checks: 15 bodies equal, 4 of them with a random single-bit or mixed type on every rule.
- **SET_FACE_AND_TEMPLATE (verified, long connection, `write_record`).**
  - Start: NET_DVR_StartRemoteConfig, command 0x1120b6, 168-byte start structure. Same map as the
    GET: 32 bytes copied, the LE32 at 36 as BE32.
  - Data: NET_DVR_SendRemoteConfig.
    - Only data type 3 is accepted.
    - dwSize must be 184. A dwBufSize below 184 returns TRUE and sends nothing; a larger one sends
      the same packet.
    - Packet: BE32 total, BE32 1, then an item in the GET item form: BE16 232, the 32 bytes at 4,
      the template length (structure LE32 at 48) as BE32 at 40, the picture length (LE32 at 36)
      as BE32 at 36, then the template and the picture.
    - The SDK reads the buffers through the pointers at 56 and 40. Over 4,096 / 204,800 bytes it
      refuses with 17. A NULL pointer with a length sends zeros; the codec refuses that case and
      takes the bytes in `buffers`.
    - Structure bytes 64..183 are ignored.
  - Answer: status items, then the 1000 end block (status 1000; 1002 fails).
    - Each item has a BE16 at 0 that must be at least 168 (validated).
    - The 33 bytes at 4 are copied into a 168-byte structure starting with dwSize 168 (data
      callback).
  - Checks:
    - 11 data packets equal: random structures and buffers, zero lengths, 0xFF structure, both
      maxima.
    - 10 status items equal.
    - Refused on both sides: each length over its maximum, dwBufSize 180, data types 2 and 4,
      dwSize 0 and 188.
    - The whole exchange (start, ACK, data, status item, end) gives the same callback and status.
  - `write_record` needs `_allow_write=True` and `_allow_biometric=True`; nothing is sent before.
- **SET_FACE_DETECT (verified).**
  - Shape, from the paired GET_FACE_DETECT: SetDeviceConfig, dwCount 1, 76-byte condition and
    892-byte structure.
  - The SDK checks dwSize: with 892 at 0 it sends 0x113206, the condition's 80-byte tail and then
    the body (1,004 bytes). With dwSize 0, or a buffer of 888, 896, 900 or 1,024 bytes, it
    refuses locally with 17. The bulk survey sent structures without dwSize, hence its
    `no single request`.
  - No validated structure byte (64-byte blocks of 0x01, none refused). The learner maps the
    whole condition + structure.
  - Checks: 12 inputs (random conditions and structures, all-0xFF, zero, NULs in strings), all
    equal. 6 logins: same command and tail.
- **GET_HEATMAP_RESULT (verified, long connection, `read_records`).**
  - Start command 0x113429, 152-byte start structure (learned map), 1001 data blocks (BE32 count,
    one item), 1000 end block (26: GetNext 1003).
  - Why nothing was delivered before: the SDK hands the structure to GetNextRemoteConfig only with
    an output buffer of at most 168 bytes (the structure size), the lever that also opened VQD.
    The 4 KiB and 64 KiB buffers used before got nothing. Callback mode never delivers it, and
    "m_fnNewCallback is NULL" is only the GetNext error path.
  - Item: a 156-byte head, then the picture (BE32 length at 20) and the array (BE16 lines at 36 ×
    BE16 columns at 38 bytes). One byte short of head + picture + array is refused.
  - First four head bytes: accepted when one of bytes 0, 1, 3 has a value its own table accepts.
    Measured with the others zero: bytes 0 and 3 any nonzero value, byte 1 from 156, byte 2 never.
    The tables agree with the SDK on 17 combinations.
  - Structure (168 bytes, dwSize 168):
    - the head fields (two NET_DVR_TIME_EX, three BE32 as LE32, the byte at 40 at 56);
    - the picture length as LE32 at 20 with a pointer at 24;
    - lines / columns as LE16 at 44 / 46 with a pointer at 48.
    - The pointers address one SDK copy of the picture then the array. The native view returns
      the structure with the pointer fields at 0 and the buffers separately; the capture reads them
      through the pointers.
  - Head byte 40 changes what GetNext streams after the structure: 0 picture and array, 0xC0 the
    structure only, 1 nothing with some heads. Only 0 is measured end to end, so the codec holds it
    (`held`).
  - Pictures up to 262,144 bytes and arrays up to 512 × 512 were accepted; larger sizes were not
    measured and are refused natively.
  - Checks: 14 items equal; 4 edge items refused on both sides; two blocks in order. Not
    biometric: `read_records` needs no opt-in.
- **Group "refused locally with 17"** (GET/SET_VCA_LINE_SEGMENT, GET_CALIBRATE_POINT, SET_FACE):
  I set every bit of the second login reply alone (bytes 4..251). None of them makes the SDK send
  a request; byte 73 bit 6 only makes the login fail. All four are also refused with 17 by
  NET_DVR_StartRemoteConfig, for every start size 0..2,048 (zeros or 0xFF after dwSize).
  Round 11 ter:
  - Whole device-type values in the login reply change nothing: 758 logins, all still 17 with
    nothing sent.
    - Byte 52, which is byDVRType and the low byte of wDevType: 0..255.
    - Byte 51: 1..255.
    - 19 types × 13 combinations of analog and IP channel counts (bytes 53 / 60).
  - With the structure right before a guard page (SETs, DVR and device paths, up to 1 MiB), the
    SDK answers 17 at once, without reading past the buffer.
  - wDevType 0..65535 (login reply bytes 66 / 67, the map measured by the preview session), one
    fresh login each, on all four forms: all 17 with nothing sent.

## Re-running

```
python tools/fn_vca_getset_capture.py capture --sdk-dir <SDK copy outside the repo> --journal <dir outside the repo> --jobs 3
python tools/fn_vca_getset_capture.py generate --journal <same dir> [--allow-partial]
python -W ignore -m unittest test_native_fn_vca_getset
```
