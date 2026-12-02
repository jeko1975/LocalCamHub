# LocalCamHub contributor instructions

- Keep runtime data outside source assets. Never commit real camera configuration, passwords, cookies, setup codes, TLS private keys, recordings, vendor SDKs or executable dependencies.
- The camera library (IrisOpenVideoLib, `iris/README.md`) is meant to manage every supported camera brand; Hikvision/EZVIZ is only the first driver. Follow `docs/LIBRARY_ARCHITECTURE.md`: shared code checks capabilities, not `provider == 'hikvision'`; vendor names and vendor SDKs stay inside that vendor's driver.
- Use fake data and temporary directories in tests. Do not contact live cameras as part of a test run.
- Preserve per-device and per-user authorization on every API and every in-flight job.
- Do not weaken Origin checks, TLS validation, protected-file permissions or camera URL restrictions.
- The server currently targets Windows; do not claim other server platforms are supported without implementation and verification.
- Run `python -W ignore -m unittest discover -p 'test_*.py'` and `node --test test_access_media.js test_updates.js test_view_assignment.js` after functional changes.
- Run `python tools/check_public_tree.py` before any release. The owner authorized GPL-3.0-only with the specific HCNetSDK permission in HCNetSDK-EXCEPTION.txt on 2026-10-21. Preserve the consistent notices and LicenseRef metadata; do not broaden the permission without explicit instruction. Vendor-side SDK clearance in THIRD_PARTY.md remains unresolved. Since 2026-12-02 the project is public on GitHub, published from a new reviewed history; development continues in a private repository. Every public update must pass `python tools/check_public_tree.py` first. Publishing packages or releases still needs the owner's explicit instruction.
