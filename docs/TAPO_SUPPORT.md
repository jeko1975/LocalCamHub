# Tapo cameras and LAN discovery

The current integration uses local RTSP and ONVIF, with no Tapo library, cloud
login, pairing or Wi-Fi configuration. Existing Hikvision/EZVIZ cameras keep
their current provider and SDK behavior. New discoveries are suggestions: the
administrator reviews and saves a camera explicitly.

## Camera connection

Select provider `tapo`, RTSP port 554 and ONVIF port 2020. Create a dedicated
**Camera Account** in the Tapo app; it is separate from the TP-Link ID. A manufacturer setup QR is an identity hint and does not guarantee that
account or bypass authentication. An explicitly encoded local RTSP URL with
user information can prefill its camera credentials in the browser only;
Wi-Fi passwords and provisioning tokens are never treated as Camera Accounts.

Use `/stream1` for the main quality or `/stream2` for the lower quality of the
same lens. Supported dual-lens models can expose `/stream6` and `/stream7` for
the telephoto lens; select paths explicitly rather than counting two qualities
as two physical lenses. ONVIF availability may cover only the wide-angle view.

Most mains-powered models expose RTSP/ONVIF Profile S; battery/solar models and
some doorbells have restrictions. Hardware revision, firmware, region and power
mode matter. Profile S does not establish two-way audio or microSD playback.
Confirm the exact model in the manufacturer's compatibility information:
[TP-Link connection guide](https://www.tp-link.com/us/support/faq/2680/),
[TP-Link RTSP/ONVIF questions](https://www.tp-link.com/uk/support/faq/4465/).

The application permits live viewing and its own continuous recording through
the existing video/archive path and quota. Tapo SDK-specific internal settings
and microSD events are not implemented in this batch: the UI hides these
features and backend settings reject a non-Hikvision provider before SDK startup.
ONVIF PTZ is offered only after the device actually reports the relevant
capabilities. No Tapo camera is currently available for a physical compatibility
check; synthetic tests do not constitute a verified model-support list.

## Manual discovery

`POST /api/ip-cameras/discover` with `{}` sends bounded WS-Discovery probes on the
configured server interface. `{"tcp_scan":true}` optionally checks only local
ports 554/2020, with a maximum of 254 LAN addresses and 16 short concurrent TCP
connections. No video stream or camera authentication is opened by discovery.
There is one scan at a time, a 30-second cooldown, a 9-second overall discovery
budget, 64 results and bounded XML/datagrams. `{"action":"cancel"}` stops it.

These endpoints require an authorized global administrator and the exact HTTPS
Origin; ordinary camera configuration permission does not authorize a LAN scan.
Authorization is checked again before returning results. The configured LAN and
server address are authoritative; a caller cannot supply another destination,
network, port or URL. XAddr URLs must match the UDP source, are never fetched,
and cannot redirect the server. Results and identity hints are not persisted.

`POST /api/ip-cameras/identify` accepts an already-decoded `hint` object with
optional host/model/label/manufacturer/MAC/device ID. It drops credentials and
URLs. QR image decoding stays in the browser. Unknown hardware stays `generic`;
an open port alone never assigns a proprietary provider.

A read-only field check contacted the owner-selected first camera using two
unicast UDP probes before a three-second LAN multicast check. The first camera
returned two valid replies; multicast found two already-configured devices.
This ran bound to a workstation interface, not through the production server
API. A silent multicast reply remains unverified, not proof of incompatibility.
No configuration, credentials, stream or motor state was changed.

## Protocol research and dependencies

The owner-supplied [GitHub topic](https://github.com/topics/tplink-tapo) contains
several unofficial approaches. [appgotapo](https://github.com/KusoKaihatsuSha/appgotapo)
and [tapo-v4-protocol](https://github.com/freeKC/tapo-v4-protocol) identify their
code as MIT-licensed. Their implementations are not copied or installed here.
The latter discusses newer authenticated local control and media/download
protocols, with different credentials from the standard RTSP Camera Account;
that is a separate future integration requiring real Tapo hardware and tests.
Do not replace the working Hikvision recording provider with a Tapo protocol.

The discovery implementation is original project code using Python's standard
library and [WS-Discovery](https://docs.oasis-open.org/ws-dd/discovery/1.1/os/wsdd-discovery-1.1-spec-os.html).
No additional Python dependency or proprietary SDK is required for this batch.
