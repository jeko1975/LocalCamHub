# External components and licensing boundaries

The project's own code uses GPL-3.0-only with the specific additional permission in [HCNetSDK-EXCEPTION.txt](HCNetSDK-EXCEPTION.txt), authorized by the owner on 2026-10-21. The custom identifier `LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception` denotes these two texts together. External components retain their own licenses; no vendor rights are granted.

- Python dependencies are declared in `pyproject.toml`; install them from their normal package distribution. Their applicable notices/licenses must be retained when redistributing a bundled application.
- MediaMTX is a separate process, not bundled here. Obtain it from https://github.com/bluenviron/mediamtx and preserve the release's license/notices. The implementation's compatibility reference is v1.21.2, not a claim that this is the newest release.
- FFmpeg and FFprobe are optional separate programs. Obtain an appropriate build from a trusted publisher and inspect its actual build configuration and license. Do not assume every FFmpeg binary has the same redistribution terms. Official licensing information: https://ffmpeg.org/legal.html.
- Hikvision HCNetSDK is optional proprietary software. No DLL, archive, vendor header or vendor license acceptance is copied into this repository. Each installer must obtain it from the vendor under the vendor's own terms. Public vendor SDK page: https://pro-av.hikvision.com/us-en/support/download/sdk/.

## GPL/vendor SDK publication gate

The source contains an optional ctypes-based SDK adapter running in a worker process. Since 2026-12-02 it is reached only when the administrator selects `"hikvision_backend": "sdk"` in `server.json`; the default native backend loads no vendor DLL, so a default installation neither needs nor contains the SDK. **Compatibility of a distributed GPL application combined with this proprietary SDK has not been cleared.** Do not distribute the SDK, a combined executable or a package requiring it as if GPL alone authorized the combination.

The owner-authorized exception now supplies GPL-side additional permission for project material whose rightsholders grant it, limited to the exact SDK archive identified in HCNetSDK-EXCEPTION.txt. Vendor permission for the intended integration/distribution is still unresolved. The exception cannot grant vendor rights or waive other authors' GPL obligations. Keeping DLLs outside Git is a packaging measure, not legal clearance. Check new contributions and SDK versions separately.

The browser/RTSP functionality and standard ONVIF paths should be documented independently of optional vendor support. Camera compatibility remains model/firmware dependent.

The project icon `assets/brand/localcamhub-icon.png`, and the application icons `tools/build_logo.py` derives from it (`site/logo.png`, `site/icon-192.png`, `site/icon-512.png`, `assets/brand/localcamhub-icon.ico`), were created for this project. They are not copied company/vendor logos. Brand names used to describe compatibility remain the property of their respective owners.


## SDK review — 2026-10-21

**Status: GPL-side permission applied with owner authorization; vendor-side clearance still pending.** The owner subsequently authorized a private GitHub backup and, on 2026-12-02, public publication of the source with the SDK adapter as an optional backend: the SDK itself is never included, and each administrator obtains it from the supplier under the supplier's terms. The vendor-side questions below remain open. The follow-up changes license notices and packaging metadata, not application behavior. The SDK-dependent features remain implemented; they have not been newly tested against physical cameras in this standalone installation.

### Component and feature map

The existing installation notice identifies **HCNetSDK V6.1.9.4 build20220412, Windows x64**, obtained as `EN-HCNetSDKV6.1.9.4_build20220412_win64.zip`. This identifies the integration reference, not a claim of support or security updates. Vendor libraries have not been copied into LocalCamHub.

| Current feature | Implementation | Requires HCNetSDK DLL |
| --- | --- | --- |
| Live viewing, camera wall, view/permission profiles, user/PC administration | RTSP, MediaMTX, optional FFmpeg, project server/browser code | No |
| PTZ, stop and presets on compatible devices | `camera_control.run` calls `camera_onvif.Onvif` before entering an SDK session | No for this path; device capabilities still vary |
| Internal camera settings, reading and saving | `camera_control.py` → `camera_native_settings` (native Python protocol); SDK device ability and DVR configuration calls only with `hikvision_backend: "sdk"` | No by default (since 2026-11-30); yes only if the administrator selects the SDK backend |
| microSD event search/download, playback preparation and scheduled archive acquisition | `native_recordings.py` / `camera_native.py`: native Python LAN protocol; project archive logic and FFmpeg | No by default; the download uses the SDK only with `hikvision_backend: "sdk"` |

`sd_recordings.library` loads `HCNetSDK.dll` with ctypes inside the project worker. Its JSON stdin/stdout boundary serves process isolation; it is not evidence that the adapter is an independent work for licensing purposes.

### What the vendor terms say, and what is missing

The public [Hikvision/HiLook MLA](https://www.hilooksecurity.com/europe/policies/materials-license-agreement/) (dated 2020-01-21) grants limited, non-transferable use rights. Clauses 3.1(c), (d) and (f) restrict redistribution, combination/incorporation and making materials available, subject to express permission and applicable law. Clause 5.2 separately addresses included open-source components. This HiLook-site agreement is evidence of vendor restrictions, **not proof of the exact contract applicable to this SDK download**.

The archive's recorded official download source is HIKMICRO. Its public [MLA](https://www.hikmicrotech.com/en_us/policy/materials-license-agreement/) (dated 2023-10-25) contains similar restrictions in 3.1(c), (d), (f). It names a different contracting entity. Applicability and any SDK-specific override must be established, not inferred from the shared product family.

The retained SDK directory contains open-source notices and an installation notice, but no separately identified proprietary MLA/EULA. The original download-time agreement was not preserved there. The [Hikvision SDK page](https://pro-av.hikvision.com/us-en/support/download/sdk/) could not be independently fetched in this review because of access blocking. Public pages cannot establish which terms were accepted for the 2022 archive. No new agreement was signed, accepted or downloaded through a consent gate during this review.

No requirement to license **our application** under MIT or Apache was identified in the public MLAs examined. HCNetSDK retains its proprietary vendor license; GPL text in bundled component notices does not make HCNetSDK itself GPL. The previous local trial authorization does not establish redistribution rights. No conclusion about fees or unrestricted commercial licensing follows from a publicly downloadable archive.

### Route that preserves the current implementation

The [GNU FAQ](https://www.gnu.org/licenses/gpl-faq.en.html#GPLIncompatibleLibs) describes an additional permission under GPLv3 section 7 for non-system libraries. Only appropriate rightsholders can grant it. Process separation alone is inconclusive: see [aggregation guidance](https://www.gnu.org/licenses/gpl-faq.en.html#MereAggregation). Private use does not require public release: [private modifications](https://www.gnu.org/licenses/gpl-faq.en.html#GPLRequireSourcePostedPublic). Vendor obligations still apply locally.

The operative additional permission is now in [HCNetSDK-EXCEPTION.txt](HCNetSDK-EXCEPTION.txt). It retains GPLv3 source obligations for LocalCamHub while permitting the specified SDK combination on the granting holders' side. It covers only the identified unmodified SDK archive and supplied runtime dependencies, and grants no vendor rights. The tracked source notices identify LocalCamHub contributors; this notice review is not a legal determination of ownership. The permission applies only to rights each grantor controls. Future contributions and SDK versions require separate review; this is not a blanket permission for proprietary modules.

Before that route can be cleared, obtain the applicable agreement and written vendor confirmation covering these exact questions:

1. Which entity and agreement/version govern this archive and the intended local integration?
2. May this application use HCNetSDK under GPL-3.0-only with the narrowly described additional permission?
3. May the original adapter source, including API signatures and structures, be published, with no vendor headers, examples or DLLs bundled? Which copied/interface material, if any, needs a separate grant?
4. May each end user independently obtain and install the SDK? If bundling is desired later, which files may be redistributed, under which notices, terms and fees?

No vendor contact was made. The owner's newly authorized linking permission does not answer those vendor questions. Conversely, a different application license would not itself remove the vendor restrictions.

Replacing SD/settings integration with ONVIF or ISAPI is a possible engineering investigation, not verified feature parity. The [official ISAPI guide portal](https://tpp.hikvision.com/download/ISAPI_OTAP?type=1) also requires an MLA for restricted documentation. A separate proprietary bridge would still need its own permissions and a genuine independence assessment. Neither alternative is declared a completed solution, and no camera feature was removed.

## Optional local plate-recognition dependencies

The optional worker uses [fast-alpr](https://github.com/ankandrew/fast-alpr),
[open-image-models](https://github.com/ankandrew/open-image-models) and
[fast-plate-ocr](https://github.com/ankandrew/fast-plate-ocr). Their code repositories
identify MIT licensing; follow each upstream's notices and dependencies. Model
weights are separate artifacts: consult their upstream provenance and conditions
rather than inferring a weight license from a Python package license.

No model weights or compiled worker are included in this repository. For the
current integration, independently obtain these upstream artifacts and place them
under the server data folder `plate-models/`:

- `detector/yolo-v9-t-384-license-plates-end2end.onnx` from the
  [detector assets release](https://github.com/ankandrew/open-image-models/releases/tag/assets).
- `ocr/cct_xs_v2_global.onnx` and `ocr/cct_xs_v2_global_plate_config.yaml` from the
  [OCR model release](https://github.com/ankandrew/cnn-ocr-lp/releases/tag/arg-plates).

Other models from the same two releases can be selected with an optional
`plate-models/worker.json` (see [docs/PLATE_MODELS.md](docs/PLATE_MODELS.md)); without it the
worker uses exactly the two files above. Licensing notes checked on 2026-11-26:

- The code repositories (fast-alpr, open-image-models, fast-plate-ocr) declare MIT.
- The `yolo-v9-*-license-plates-end2end.onnx` detectors (t-256 to t-640, s-608) are published
  as release assets of open-image-models without a separate weight license. They were
  trained with [YOLOv9](https://github.com/WongKinYiu/yolov9), whose code is GPL-3.0; that
  is compatible with this GPL-3.0-only project. The training data provenance is not
  documented upstream.
- The OCR weights (`cct_*_global`, `*_mobile_vit_v2_ocr`) are release assets of fast-plate-ocr
  (MIT repository) without a separate weight license. The training data provenance is
  only partly documented upstream.

The worker must be built separately with `plate_worker.spec`; it reads only local
files. See the [ALPR reference](https://ankandrew.github.io/fast-alpr/latest/reference/)
and [OCR model documentation](https://ankandrew.github.io/fast-plate-ocr/latest/inference/model_zoo/).
This optional component does not replace the vendor SDK for SD/PTZ/settings.

## Native protocol implementation — 2026-10-23

The SD acquisition path now uses independently generated Python frames, not the
HCNetSDK DLL. The legacy DLL adapter remains for internal settings. This is a
feature-boundary change, not a statement that all vendor dependencies are removed.

`camera_native_auth.py` adapts only the device command-authentication AES helpers
from pyEzvizApi (`pyezvizapi/hcnetsdk.py`), revision
605e5bad78b073984cf466b9f2ca6d9e5beb7ba8, under Apache-2.0. See
[upstream source](https://github.com/RenierM26/pyEzvizApi/blob/605e5bad78b073984cf466b9f2ca6d9e5beb7ba8/pyezvizapi/hcnetsdk.py),
[retained license](third_party/pyezvizapi/LICENSE) and
[attribution and changes](third_party/pyezvizapi/NOTICE). Those helpers keep their
Apache-2.0 notice; the application's own modules keep the project license. No
proprietary SDK, headers, captured authentication data or media is vendored.

### pyEzvizApi in `camera_native_auth_sdk.py`

- Component: pyEzvizApi (RenierM26/pyEzvizApi), file `pyezvizapi/hcnetsdk.py`,
  [upstream source](https://github.com/RenierM26/pyEzvizApi/blob/06d7783509da10ced86cd04c1ae842a996b08070/pyezvizapi/hcnetsdk.py).
- Revision: 06d7783509da10ced86cd04c1ae842a996b08070.
- Licence: Apache License, Version 2.0; copyright pyEzvizApi contributors. The module
  keeps its `SPDX-License-Identifier: Apache-2.0` header.
- What is adapted: only the command-auth MAC mask term
  (`_hcnetsdk_command_port_auth_mask`, here `auth_mask`). Changes by LocalCamHub
  contributors, 2026-11-27: standalone helper with generic validation errors; the time,
  base and seed terms around it (`sdk_auth_word`) were measured black-box by LocalCamHub
  contributors on a loopback bench, not taken from upstream.
- Notice and licence text: [third_party/pyezvizapi/NOTICE](third_party/pyezvizapi/NOTICE)
  (attribution and changes for both `camera_native_auth.py` and this module) and
  [third_party/pyezvizapi/LICENSE](third_party/pyezvizapi/LICENSE).
- Use: `camera_native_session_v2.SessionV2` signs requests with it; since 2026-11-27 that
  session is used by the production microSD search/download path
  (`native_recordings`). No proprietary SDK, vendor header, key or captured frame is
  included.

`camera_native_ezviz_isapi.py` only cites pyEzvizApi revisions 57be4a4f / 06d77835 as
the public source of endpoint names (read as text, no code copied).

### pyEzvizApi in `camera_native_stream_header.py` and the stream fixtures

- Component: pyEzvizApi (RenierM26/pyEzvizApi), files `pyezvizapi/streaming/media/header.py`,
  `pyezvizapi/streaming/local/packets.py`, `pyezvizapi/streaming/local/payloads.py` and the
  synthetic fixtures `tests/fixtures/stream/mpeg_ps_h264.hex` and `x80_idmx_hevc.hex` (PR #287),
  [upstream tree](https://github.com/RenierM26/pyEzvizApi/tree/57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772).
- Revision: 57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772.
- Licence: Apache License, Version 2.0; copyright pyEzvizApi contributors. The module keeps
  its `SPDX-License-Identifier: Apache-2.0` header.
- What is adapted: the 40-byte IMKH v1.1 field layout and codec-code tables (`parse_imkh`),
  the little-endian length prefix, `55 66 77 88` SSRC sentinel and `0x0D` shim of IDMX/RTP
  records (`iter_idmx_records`, strict reader only: the upstream sentinel-scanning resync is
  not ported), and the two synthetic hex fixtures (copied as hex into
  `test_stream_remux_fixtures.json`, with the SHA-256 values asserted upstream). Changes by
  LocalCamHub contributors, 2026-11-27: standalone helpers, fail-closed errors.
- Ideas re-implemented without copying code (no Apache notice needed in those modules, cited
  in their docstrings): complete-prefix MPEG-PS walking and PTS-span wrap handling
  (`mpegps.py`) in `camera_native_stream_remux.py`; descriptor-backed RFC 3640 AAC only
  (PR #309) in `camera_native_rtp.py`.
- Notice and licence text: [third_party/pyezvizapi/NOTICE](third_party/pyezvizapi/NOTICE) and
  [third_party/pyezvizapi/LICENSE](third_party/pyezvizapi/LICENSE). No camera capture, key or
  proprietary SDK material is included.

Corrections from the pyEzvizApi comparison (2026-11-27, revision
57be4a4fd27bbd50237cf7ceeecd2d9c2f34f772, Apache License, Version 2.0, read as text):
the timed auth-word addend of `camera_native_auth.py` (`timed_addend`, rule of
`streaming/local/hcnetsdk/protocol_types/framing.py`), the announced block-19 words in
`camera_native.Session.download` (`streaming/local/playback.py` `_metadata`), the logout
status and serial check (`streaming/local/sd_session.py`) and the reset after an
unanswered PTZ start (`streaming/local/hcnetsdk/requests.py`, `api.py` `ptz_control`)
are re-implementations of ideas, verified against the original SDK on the loopback bench;
no upstream code was copied. Attribution: [third_party/pyezvizapi/NOTICE](third_party/pyezvizapi/NOTICE).

## Local QR photograph decoding

jsQR 1.4.0, Authors listed by upstream package.json: Cosmo Wolfe and Jefff Nelson; jsQR contributors, is distributed unchanged under Apache-2.0.
The source is pinned to [upstream revision 8e6a036beafa7053dd44b1b76ac578d22b1b3311](https://github.com/cozmo/jsQR/tree/8e6a036beafa7053dd44b1b76ac578d22b1b3311).
See [license](third_party/jsqr/LICENSE) and [source, checksums and attribution](third_party/jsqr/NOTICE).
The browser loads the decoder from this server, without a CDN. Selected photographs stay in browser memory.
The QR helper extracts only a validated private IPv4 address, device model and display name; it does not treat provisioning codes as camera authentication.
