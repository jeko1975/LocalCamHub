# IrisOpenVideoLib

*One eye on every camera.* The iris is the part of the eye that turns what
comes through the lens into a clear view. IrisOpenVideoLib does the same for IP cameras:
one open Python library to discover, watch, control and maintain cameras of
different brands on your own network, with no cloud account in between.

> **Status: pre-release (0.1).** IrisOpenVideoLib was extracted from
> [LocalCamHub](../README.md), where the same code runs today. Source:
> [github.com/jeko1975/IrisOpenVideoLib](https://github.com/jeko1975/IrisOpenVideoLib),
> Apache License 2.0. Interfaces may still change before 1.0; messages
> are partly in Italian.

## What it does

| Area | Operations |
| --- | --- |
| Discovery | Find cameras on the LAN (WS-Discovery, vendor discovery protocols, bounded port probes) and propose a configuration |
| Live | Main and sub stream per lens, snapshots |
| PTZ | Move with automatic stop, presets, where the camera declares it |
| Settings | Read and change image, encoding, recording, audio and network settings |
| Storage | Search and download recordings from the camera's microSD |
| Events | Alarm and motion events |
| Audio | Two-way audio and camera audio codecs |
| Maintenance | Device information, logs, time, reboot and similar operations |

Every operation exists only where a driver has **measured** it for a model.
A camera exposes the capabilities its driver declares, nothing more.

## Supported cameras

| Brand | Driver | What works today | Evidence |
| --- | --- | --- | --- |
| Hikvision / EZVIZ | Native LAN protocol (port 8000) + ISAPI, pure Python | Live, PTZ, settings, microSD search and download, events, audio, maintenance | Compared byte for byte with the vendor SDK on a loopback bench; microSD download verified on EZVIZ C6N, H8c and C90 (both lenses) |
| Tapo | ONVIF + RTSP | Live, recording on the server, ONVIF PTZ when the camera reports it | Synthetic tests only, no physical check yet |
| Any ONVIF Profile S camera | ONVIF + RTSP | Live, snapshot, PTZ when reported | Synthetic tests |

More brands follow. Each starts from ONVIF and gains brand-specific functions
only after they are measured on a real device.

Evidence levels used throughout the project:

- `implemented_loopback`: implemented and tested against a fake device;
- `sdk_compared`: matches the vendor's own SDK byte for byte on the bench;
- `verified_physical`: checked on a real camera, model and firmware recorded;
- `not_applicable_available_devices`: no available device supports it;
- `not_done`: not implemented, with the exact reason.

## Principles

- **Local only.** Talks to cameras on your LAN. No cloud login, no telemetry.
- **No vendor SDK required.** Drivers speak the camera protocols in Python. A
  vendor SDK may serve as an optional reference on the test bench, never as a
  runtime dependency of the core.
- **Measured, not guessed.** Only reply shapes seen on the bench or on a
  real camera are accepted; anything else fails closed.
- **No retry after an uncertain send.** If a command may have reached the
  camera, IrisOpenVideoLib reports it instead of sending it again.
- **Explicit gates.** Writes need `_allow_write=True`, destructive actions
  `_allow_destructive=True`, motion `_allow_motion=True`, audio output
  `_allow_audio_output=True`. The gates are checked before anything else.
- **Secrets stay secret.** Credentials are never logged or printed.

## Architecture

```
iris/
  core/        identity, capability model, common operations, errors, gates
  onvif/       ONVIF device, media and PTZ (shared by many brands)
  rtsp/        live streams and recording helpers
  hikvision/   native protocol, ISAPI, EZVIZ variants
  tapo/        Tapo defaults on top of ONVIF and RTSP
```

The layout above is the target. The code currently lives in LocalCamHub as
`camera_native_*.py`, `camera_onvif.py`, `camera_discovery.py` and
`camera_autoconfig.py`. The migration plan and the rules for new code are in
[docs/LIBRARY_ARCHITECTURE.md](../docs/LIBRARY_ARCHITECTURE.md).

## Adding a brand

1. Start from the ONVIF driver: most cameras need nothing else for live and PTZ.
2. Add a brand driver only for functions ONVIF does not cover.
3. Implement against a fake device first, with tests that never touch a
   real camera.
4. Declare a capability only after it is measured, and record the model and
   firmware it was verified on.
5. Keep vendor names, structures and SDKs inside the brand driver.

## Requirements

Python 3.12 or later. Live streaming and format conversion use FFmpeg and
MediaMTX, which are not bundled.

## License

Apache License 2.0 (owner decision, 2026-12-02). Some helpers are adapted from
pyEzvizApi, also Apache-2.0; their attribution is in `third_party/pyezvizapi/NOTICE`.
Inside LocalCamHub the same modules keep the LocalCamHub license
([LICENSE](../LICENSE), [HCNetSDK-EXCEPTION.txt](../HCNetSDK-EXCEPTION.txt)); the
library itself loads no vendor SDK. Third-party material is listed in
[THIRD_PARTY.md](../THIRD_PARTY.md).

IrisOpenVideoLib is an independent project and is not affiliated with or endorsed by
any camera manufacturer. Brand names are used only to state compatibility.
