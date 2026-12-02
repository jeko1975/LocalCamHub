# Native runtime (`runtime` family, 39 local SDK functions)

Module: `camera_native_runtime.py` (`Runtime`, `default()`, `error_message`, `sdk_knows`).
Tests: `test_native_runtime.py` (no DLL). Capture: `tools/runtime_sdk_capture.py` ->
`test_runtime_sdk_fixtures.json` (original HCNetSDK V6.1.9.4, no device: errors are
produced by the loopback fake device of `tools/sdk_oracle.py`). Coverage:
`docs/coverage/runtime.json` (18 sdk_compared, 8 client-side equivalents, 13 not done).

## What is reproduced (measured on the SDK)

| Area | SDK behaviour | Native |
| --- | --- | --- |
| Lifecycle | calls after `Cleanup` fail with 3; a second `Cleanup` fails; `GetSDKVersion` is 0 after `Cleanup` | same |
| Versions | `GetSDKVersion` `0x00060001`, `GetSDKBuildVersion` `0x06010904` | same constants |
| Timeouts | `SetConnectTime`, `SetRecvTimeOut`, `SetReconnect` accept every DWORD (0 and `0xFFFFFFFF` too) | same results; the *effective* native values are clamped (connect 0.3..75 s, receive 1..60 s) |
| Modes | `SetCapturePictureMode` / `SetNetworkEnvironment` accept 0/1, else 17; `SetNetworkEnvironment` keeps an earlier error | same |
| Valid IP | `SetValidIP(v6)` accepts an index below the local address count, else 17 | same rule on the local enumeration |
| Local cfg | `GetSDKLocalCfg` types 0..14 and 16..22 write fixed-size blocks (e.g. 3: four 5000 ms module timeouts, 10: 120000 ms / 1 failure online check, 20: certificate folder); 15 and 23..39 fail with 17 | same sizes and defaults; type 20 starts empty (the SDK fills it with its own folder) |
| Counters | `GetSDKAbility` writes 12 DWORDs; `GetSDKState` 21 DWORDs, first = open logins | same; `camera_native_session_api` registers sessions |
| Last error | per thread; examples: connect failure 7, peer closes 9, peer silent 10, NULL/invalid parameter 17, unknown user 47 | thread-local, same codes from the native session API |
| Error text | `GetErrorMsg` argument is output-only; 758 codes have a text, the rest of the swept ranges answer `Unknown Error` | own short texts; the known/unknown partition is the measured one (`SDK_UNKNOWN_RANGES`) |

Vendor message texts are not copied: the fixture keeps a SHA-256 prefix and the length of
each text, so a future comparison can check equality without storing the text.

Not reproduced, by design: the SDK's log file format (native: rotating
`LocalCamHubNative.log`, 5 MiB x 3), vendor component loading (`LoadAllCom`,
`LoadAdditionalLib`), memory pools, window-message and display APIs.

## Unverified / not done

- Default connect wait (3000 ms), tries (3), receive timeout (5000 ms) and reconnect
  interval (30000 ms) are documented defaults; the SDK has no getter, they were not read.
- `SetExceptionCallBack_V30` registration matches; when the SDK fires its callbacks was not
  measured (it needs a long-lived session losing its heartbeat).
- `GetLastErrorModelCode`, `SetLogPrintAction`, `SetDevXmlLen`, `SetSDKSecretKey`,
  `SetSimAbilityPath`, `Get/SetOverlayFontPath`, `IsSupport`, `SetShowMode`,
  `SetDVRMessage`, `ReleaseSDKMemPool`, `LoadAllCom`, `LoadAdditionalLib`: not called
  (signature or meaning not established, or no native consumer).
- First-reply status 39 crashes the SDK inside `NET_DVR_Login_V40`; it is skipped.
