# IrisOpenVideoLib: multi-vendor camera library

**Owner decision, 2026-12-02:** the camera library is meant to become an open
library, named **IrisOpenVideoLib** (see [iris/README.md](../iris/README.md)),
for managing every supported camera. Hikvision/EZVIZ is the starting
point, not the scope. Everything written from now on must leave room for other
manufacturers.

This document records that direction, where the code stands today, and the
rules new work follows until the restructuring described below is done.

## Where the code stands

| Layer | Today | Brand-specific? |
| --- | --- | --- |
| Hikvision/EZVIZ native protocol (port 8000) | [`localcamhub_app/cameras/hikvision/`](../localcamhub_app/cameras/hikvision/), measured against HCNetSDK on the loopback bench and partly on real cameras | Yes, deep driver |
| Hikvision ISAPI over the native tunnel | `camera_native_stdxml.py`, `camera_native_ezviz_isapi.py` | Yes |
| ONVIF (device, media, PTZ) | `camera_onvif.py` | No, shared protocol |
| RTSP live and recording | `video_engine.py`, `stream_recordings.py`, MediaMTX | No |
| Discovery | `camera_discovery.py` (WS-Discovery = ONVIF, SADP = Hikvision, TCP probe) | Mixed |
| Autoconfiguration | `camera_autoconfig.py` | Mixed |
| Tapo | RTSP + ONVIF only, see `TAPO_SUPPORT.md` | Rules only |

The camera row carries `provider` in `hikvision | tapo | generic`. Brand checks
are written inline in several places, for example:

- `ip_cameras.capabilities()` turns `provider == 'hikvision'` into
  `internal_settings` and `sd_events`;
- `camera_routes.py` refuses settings read/save for other providers;
- `native_recordings.py` refuses microSD access for other providers;
- `camera_onvif.py`, `camera_discovery.py`, `camera_autoconfig.py` pick ports,
  paths and brand names per provider.

The capability flags already exist and the UI already hides what a camera does
not offer. They are the seam the library grows from.

## Target shape

1. **Core, brand-neutral.** Camera identity, a capability model, and the common
   operations: live streams, snapshot, PTZ, settings groups, storage search and
   download, events/alarms, two-way audio, discovery, maintenance. The
   existing safety rules belong here, not to one brand: measured reply shapes
   only, unknown shapes fail closed, no retry after an uncertain send, writes
   behind `_allow_write=True`, destructive actions behind
   `_allow_destructive=True`, motion behind `_allow_motion=True`, audio output
   behind `_allow_audio_output=True`.
2. **Shared protocol drivers.** ONVIF (Profile S/G/T), RTSP, and HTTP APIs that
   several brands share. A brand that speaks ONVIF gets the common operations
   from here without a driver of its own.
3. **Brand drivers.** `hikvision` (native protocol + ISAPI; EZVIZ as a variant),
   `tapo`, and later others (for example Dahua/Amcrest HTTP CGI, Reolink HTTP
   API, Axis VAPIX). A driver declares the capabilities it has **measured** for
   a model and firmware; the core and the UI read only those declarations.

Evidence statuses stay the same for every driver (`implemented_loopback`,
`sdk_compared`, `verified_physical`, `not_applicable_available_devices`,
`not_done`) and are recorded per driver and per model.

## Rules for new work, effective now

- Server and UI code asks the capability model (`ip_cameras.capabilities()` or
  its successor) whether a camera can do something. Do not add new
  `provider == 'hikvision'` checks outside the Hikvision driver.
- Brand-neutral concepts get brand-neutral names in shared code. Vendor names
  (`NET_DVR_*`, ISAPI paths, SADP fields) stay inside that vendor's driver.
- No vendor SDK in the core. A vendor SDK may only serve as an optional bench
  oracle or as an adapter hidden inside that vendor's driver.
- A new provider is added to `ip_cameras.py`, `camera_discovery.py` and
  `camera_autoconfig.py` together, with capabilities off until measured.

## Migration, in order

The application groups its camera modules under `localcamhub_app/cameras/`. The Iris exporter reads that layout and produces the standalone `iris` package. The driver registry and the switch to the standalone library follow the steps below.

1. Driver registry and capability model: one place that maps a camera row to
   its driver and capabilities; replace the inline provider checks listed
   above with capability checks. No file moves.
2. Put ONVIF and Tapo behind the registry as the first non-Hikvision drivers.
3. Package layout `iris/core`, `iris/onvif`, `iris/rtsp`,
   `iris/hikvision`, `iris/tapo` with thin compatibility modules under
   the old `camera_native_*` names until every caller has moved.
4. New brands, each starting from ONVIF and adding brand-specific functions
   only where measured on a real device.

## Open decisions for the owner

- Decided 2026-12-02: the library is published on its own as
  [IrisOpenVideoLib](https://github.com/jeko1975/IrisOpenVideoLib) under Apache-2.0,
  built from this repository with `python tools/build_iris_package.py OUT_DIR` (package
  `iris`, no vendor SDK adapter). Until step 3 above, LocalCamHub keeps its own copies in `localcamhub_app/cameras/`
  and the library is refreshed by rebuilding it.
- Which brands come next, which depends on the cameras available for physical
  verification.
