<!-- SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception -->
# Long-connection identifiers left by the bulk codec (HCNetSDK V6.1.9.4)

Round 11 ter (2026-12-01). These six identifiers were `not_done` in the bulk codec with "every
Get/Set*Config shape refused; the SDK sends this identifier through NET_DVR_StartRemoteConfig":
GET/SET_FORM_DATA, GET_ALARM_INFO, GET_REC_PASSBACK_TASK_EXECUTABLE, GET_FIGURE and
GET_NOTICE_VIDEO_DATA.
- Status per name: `docs/coverage/fn_longconn.json`. The inventory merge keeps the stronger of
  the statuses.
- **Loopback bench only, synthetic data, no camera contacted**; production does not use these
  modules.

## Files

| File | Content |
| --- | --- |
| `camera_native_fn_longconn.py` | `read_records` / `record_view` over this block's measured rows. The session (`camera_native_fn_vca_getset.session`, public) and the record views are those of `camera_native_fn_vca_getset`, imported read-only. Same opt-ins as that module and the bulk codec, checked before anything is sent: a row not marked `biometric: False` needs `_allow_biometric=True`; a row whose name may hold credentials (`secret_bearing`) or marked `secret: True` needs `_allow_secret_bytes=True`. The five measured rows need neither. |
| `camera_native_fn_longconn_layouts.py` | GENERATED (`tools/fn_longconn_capture.py generate`): verified rows only |
| `tools/fn_longconn_capture.py` | Owner-run capture. It uses the `tools/fn_getset_capture.py` pipeline and the long-connection helpers of `tools/fn_vca_getset_capture.py`, with its own record hook. |
| `test_fn_longconn_sdk_fixtures.json` | SDK digests of every check item and the SDK start request of each row |
| `test_native_fn_longconn.py` | Rebuilds the check items from their labels and compares the native views with the digests |

## What was found

The generic long-connection survey (`tools/bulk_remote_capture.py`) stopped for reasons of its
own, not of the SDK:
- the structures hold pointers to SDK copies of the item bytes, so they "kept changing with the
  item length";
- one structure is over its 64 KiB limit;
- the index-pattern items are shorter than the heads.

Measured here one item byte at a time, then lengths and buffers at their edges. The buffers are
read through the structure's pointers in the data callback. The native view returns the
structure with the pointer fields at 0 and the buffers by pointer offset.

- **GET_ALARM_INFO (verified, but it carries no data).**
  - Start command 0x106303, 224-byte start structure (learned map).
  - Every item gives the same 528-byte structure, all zero: items of 1..1,024 bytes, zero,
    random, all-0xFF or framed BE16 / BE32, under 40 start structures (random and plausible).
    Block kind 27 gives nothing.
  - The SDK copies nothing from the item, and the native view does the same.
- **GET_FIGURE (verified).**
  - Constant start tail.
  - Item = BE32 N, then N bytes. The 16-byte structure holds N as LE32 at 0 and a pointer at 8
    to a copy of the N bytes (also for N = 0).
  - The SDK also accepts an item one byte short and reads past it; the codec refuses it.
  - N up to 4 MiB was accepted; larger values are refused natively.
- **GET_NOTICE_VIDEO_DATA (verified).**
  - 260-byte start structure (learned map).
  - Item = a 72-byte head with BE32 N at 4, then N bytes from 72.
  - The callback reports 2,097,412 bytes: LE32 80 at 0, N as LE32 at 4, a pointer at 8 to the
    copy, head byte 8 at 16, zeros after.
  - The SDK only checks 68 + N bytes and reads the last 4 past the item; the codec needs 72 + N.
  - The first head word is accepted when one of its bytes has a value that byte's own table
    accepts. Measured with the others zero: byte 0 any nonzero value, byte 1 from 72, bytes 2 and
    3 never on their own.
- **GET_FORM_DATA (verified).**
  - 4-byte start structure (dwSize only, constant 10-byte tail).
  - The item is a string. The 1,792-byte structure holds:
    - dwSize 88;
    - a pointer at 8 to its own block at 88;
    - 568 and 1 at 16 / 20;
    - count 1 at 88;
    - a pointer at 96 to a copy of the string;
    - its length as LE32 at 104.
  - The length is the item's up to its first NUL, or the whole item without one; 65,536 bytes
    were tried.
- **GET_REC_PASSBACK_TASK_EXECUTABLE (verified).**
  - Constant start tail.
  - The item is a fixed 78-byte head → a 332-byte structure (learned map: dwSize 332, copies,
    a BE32 as LE32). No byte is validated.
  - From 78 bytes on the structure is the same and extra bytes are ignored. Shorter items are
    read past by the SDK and refused natively.
  - Why earlier scans saw random "validated" bytes: the fake peer closing right after the end
    block sometimes adds a 1002 status after the 1000. A session with the structure and a first
    status 1000 is a delivery.
  - Checks: 11 items equal.
- **SET_FORM_DATA (not done).**
  - Start command 0x112205, 4-byte start structure.
  - NET_DVR_SendRemoteConfig, any data type 0..11:
    - below 88 bytes: TRUE and nothing sent;
    - 88 bytes and more: 17 with nothing sent.
  - This also holds with the GET structure's form (pointers to the count / string / length
    block, the block inline at 88) and with each of bytes 4..87 at 1 or 0xFF. The accepted
    content was not found.
  - **Guard page (round 11 ter bis).** The buffer ends right at a PAGE_NOACCESS page, with only
    k bytes readable:
    - data types 0..10, 12..63 and some large values: 17 with k = 0, no fault, nothing sent.
      The SDK refuses them before reading the buffer.
    - type 11: from 88 bytes it reads exactly the first 4 bytes (dwSize) and answers 17, for
      every dwSize 0..4,096 and some large values.
  - **Login variants.** One fresh login each, types 0 and 11, always 17 with nothing sent:
    - every bit of the second login reply flipped alone (bytes 4..251; byte 73 bit 6 only
      makes the login fail);
    - byte 52 (byDVRType) and byte 51, 0..255;
    - wDevType (bytes 66 / 67): every value 0..1,023, each high byte with low bytes
      0/1/2/3/0x30/0x80/0xFF, and the first 200 values of six equal ranges.
  - **Exhausted at the bench.** A further step needs a real device trace or vendor
    documentation.

## Re-running

```
python tools/fn_longconn_capture.py capture --sdk-dir <SDK copy outside the repo> --journal <dir outside the repo>
python tools/fn_longconn_capture.py generate --journal <same dir> [--allow-partial]
python -W ignore -m unittest test_native_fn_longconn
```
