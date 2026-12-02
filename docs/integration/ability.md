# Native device abilities (`ability` family)

Module: `camera_native_ability_types.py` (`request_tail`, `output`, `xml`,
`get_device_ability`). The three abilities used by `camera_control` stay in
`camera_native_ability.py` (unchanged). Tests: `test_native_ability_types.py`.
Capture: `tools/ability_sdk_capture.py` -> `test_ability_sdk_fixtures.json`.
Coverage: `docs/coverage/ability.json`.

## Wire form (compared byte for byte with the SDK)

`NET_DVR_GetDeviceAbility(type, input)` sends command `0x11000` with tail
`BE32(type) + input` (input verbatim, no NUL added; NULL input = type only) for all 139
swept types: 0x000-0x01F, 0x100-0x10F, 0x200-0x20F, 0x300-0x305, 0x403-0x405,
0x500-0x505 .. 0x800-0x805, 0x1000-0x1003. Types 0x400/0x401/0x402 make the SDK
reinterpret the input as a binary structure and send `0x1110D0` / `0x111164` /
`0x1110D1`; they are refused natively until those structures are known. Unswept types
fail closed.

## Reply handling (measured)

- the reply body is copied verbatim (binary prefix, NUL padding) and the rest of the
  output buffer is zeroed; an empty body succeeds;
- body longer than the output buffer: FALSE, error 43, buffer zeroed;
- the fourth header word is ignored;
- device status 2 -> 2, 13 -> 23, 23 -> 49, 1000 -> 1000; other statuses were not measured
  for this command and raise `UnmeasuredReply`;
- type 0x500 with the synthetic reply gave error 6 after the reply (meaning unknown).

`xml()` gives a bounded tree (text up to the first NUL, no DTD/entities).

## Limits

- Family word: the bench SDK sent `0x63000000`; the native modules send `0x63000002`, the
  value of earlier real-camera traces. Not reconciled.
- `NET_DVR_GetSTDAbility`: every one of 164 types tried failed locally with 17 using a
  4-byte condition; the argument format is not established (not done).
- Ability names are the public HCNetSDK ones; device-side content is not interpreted
  beyond the bounded XML tree. No physical camera was used.
