# Local validation — 2026-10-21

- Windows, Python 3.13. A separate virtual environment was created and installed from pyproject.toml through the public Python package index.
- 112 Python tests passed in both the existing development environment and the separate environment. Thirteen Node.js browser-behavior tests passed.
- Isolated HTTPS startup and MediaMTX health passed on loopback with temporary empty configuration, manual station approval and no real users or cameras. The certificate was verified against the generated public certificate; no system trust store was changed.
- The browser assets and neutral PNG logo were returned correctly; no production files, TLS keys, access registry or camera credentials were copied. Only an existing MediaMTX executable was used temporarily for the startup check.
- A wheel was built and inspected: 33 entries, including static UI assets and the GPL license. No runtime INI, key, certificate, camera recording, executable or SDK binary was packaged.
- Separate-environment direct dependencies tested: aiohttp 3.14.5, cryptography 50.0.2, Pillow 13.0.0, pywin32 312.
- Source-tree hygiene checking found no forbidden runtime files or known corporate identifiers. This check is not a complete independent secret/security audit.

Not verified: all physical camera models, SDK-dependent features in this new installation, other server operating systems, or production-scale multi-PC load. The private GitHub Windows/Python 3.12 CI passed on the previous revision (5662372).

The vendor SDK/GPL distribution compatibility remains a documented publication gate in THIRD_PARTY.md. The owner has not authorized publication.

## License packaging follow-up — 2026-10-21

- Applied the owner-authorized GPLv3 HCNetSDK additional permission and a custom LicenseRef identifying the two license texts together.
- Verified that all 37 modified source files differ only in their license header; Python syntax trees are unchanged. The original GPL license text is byte-identical. No functional tests were rerun for this notice/metadata-only change.
- Built and inspected a fresh local wheel: 34 entries, valid License-Expression, and byte-identical LICENSE, HCNetSDK-EXCEPTION.txt, NOTICE and THIRD_PARTY.md included under the license directory. No SDK binary or private runtime file was packaged.
- Vendor-side permission remains unresolved; these packaging checks do not establish legal clearance. No public publication or production deployment was performed. The owner subsequently authorized a private GitHub backup with links to supplier downloads/terms.

## Grouped panels and direct recording — 2026-10-23

- 124 Python tests and 16 Node.js behavior tests passed locally, including nested
  profile access filtering, group order and frame sizes, shared quota reservations,
  mixed-format rotation, local recording download without SDK, restart isolation,
  port validation, Origin checks and configuration hot reload.
- A synthetic localhost RTSP source was recorded to MP4 and MKV, decoded, and an
  H.264 preview was produced from MKV. The SDK loader was replaced with a failing
  stub during this check. No real cameras or production credentials were used.
- Full physical-camera concurrency, gapless capture and recording under long-term
  disk pressure have not been established. Other server platforms remain untested.

## Desktop distribution, access gates and plate history — 2026-10-23

- 151 Python tests and 18 Node.js behavior tests passed in the separate environment.
  The 11 newly ported native-client legacy tests explain the previous suite-count
  difference; deployment-agent-specific tests remain outside this standalone project.
- New checks cover enrollment/permission policy, web and local login, password
  categories, public installer without secrets, verified updates, plate confirmations,
  crop rotation under shared quota, expiry, camera/lens/time video associations and
  denied image/video access. Tests use fake cameras and temporary data.
- Native LocalCamHub EXE passed an isolated verified-HTTPS server check; its configured
  installer ZIP downloaded successfully. No trust-store change or physical camera
  was used for that check.
- The separate compiled plate worker detected one candidate and returned a valid JPEG
  crop from the upstream public test image. This is a smoke test, not field accuracy
  evidence. A browser fixture with synthetic readings verified the dedicated history,
  missing-media states and opening an associated sample video.
- Real-camera concurrency, long-term disk pressure and gapless capture remain unproven.
  The repository remains private and no SDK/model/executable is committed.

The browser fixture also verified the microSD fallback, selecting the matching lens
when another lens had an overlapping event. No actual SD download was performed
by this UI check. The inspected wheel had 43 entries and no runtime/private files.

## Per-channel plate video policy — 2026-10-23

153 Python tests and 18 JavaScript tests passed. New cases verify opt-in defaults,
policy persistence, union/deduplication with manual recordings, retained quota and
format, destination validation and protected configuration roundtrips. A local
browser fixture verified selecting and saving continuous recording for one camera
while another remained off. No production recording was enabled by this check.

## Default-off plate-history authorization — 2026-10-23

159 Python tests and 20 JavaScript tests passed. Six new backend tests cover legacy
and fresh defaults, user/station grants, strict booleans, camera permission limits,
revocation of image/catalog/job/file links and local-server browser identity.
The existing plate route tests now opt in explicitly. Two new UI tests verify hidden
buttons, per-camera visibility and revocation. A browser fixture independently
verified the administrator checkbox and appearance/disappearance without F5.
No real account or station was granted plate-history access during verification.
