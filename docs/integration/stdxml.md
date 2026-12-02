# Native STDXML / ISAPI tunnel (`stdxml` family)

Module: `camera_native_stdxml.py`. The two named reads (`read('services')`,
`read('device_info')`) are unchanged; the generic tunnel is `isapi_tail`,
`isapi_request` (alias `isapi_request_conv`), `tunnel_payload`, `parse_xml`,
`parse_json`, `response_status`. `NET_DVR_SDKChannelToISAPI` lives in
`camera_native_session_api.py`. Tests: `test_native_stdxml*.py` (53, of which 9 new in
`test_native_stdxml_tunnel.py`). Capture: `tools/stdxml_sdk_capture.py` ->
`test_stdxml_sdk_fixtures.json`. Coverage: `docs/coverage/stdxml.json`.

## Wire form (compared byte for byte with the SDK)

- command by method: GET `0x117000`, PUT `0x117001`, POST `0x117002`, DELETE `0x117003`;
  a lowercase method fails locally in the SDK (17);
- tail: 8 zero bytes + block(request line) [+ block(body)], block = `BE32(12+len)`,
  `BE32(len)`, `LE32(1)`, data; the request line is `METHOD /path\r\n` (the SDK appends
  `\r\n` when missing and reads the URL as a C string);
- `byForceEncrpt=1` produced the same bytes on the bench; `NET_DVR_STDXMLConfig_Conv`
  produced identical requests (start channel 1).

## Reply (measured)

The SDK skips the first 12 body bytes whatever they contain, reports `len(body) - 12` in
`dwReturnedXMLSize`, copies the rest, fails with 43 if the output buffer is smaller,
returns TRUE for an empty body and for an ISAPI `ResponseStatus` error document, and maps
wire status 2 -> 2, 13 -> 23, 23 -> 49. It did not fill the status buffer in any captured
case.

Native differences (fail closed): the 12-byte descriptor must be the form seen on a real
camera (little-endian body length, 0, 1); other statuses raise; `response_status()`
exposes `statusCode`/`subStatusCode` so callers never treat an ISAPI error as success.

## Safety

- GET only on `READ_ALLOWLIST` (deviceInfo, capabilities, time, status, video/audio inputs,
  Streaming channels, Image channels, Event triggers/capabilities, ContentMgmt Storage /
  tracks, PTZ capabilities, EZVIZ servicesSwitch; query only `?format=json`); no users,
  security, reboot or factory endpoints.
- PUT/POST/DELETE need `_allow_write=True`, checked before any other argument; paths are
  ASCII, no `..`/`//`/CR/LF.
- XML: UTF-8 only, no DTD, entities (except the five predefined), character references,
  processing instructions, BOM or NUL; depth 32, 4096 nodes, 256 KiB. JSON: duplicate keys
  and non-finite numbers rejected, depth 32.
- One send per call, no retry, no HTTP fallback, 0.1..10 s deadline before connect.

## Limits

No write was ever sent to a camera; the allowlisted GETs other than the two named reads
were not run on a camera. Channel conversion of `_Conv` for NVR/IP-channel devices,
encryption (`security=1&iv=`), multipart and the status buffer remain unmeasured.
