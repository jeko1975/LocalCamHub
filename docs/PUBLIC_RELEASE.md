# Public release

LocalCamHub is public on GitHub since 2026-12-02. The camera library is published on its
own as [IrisOpenVideoLib](https://github.com/jeko1975/IrisOpenVideoLib) (Apache-2.0).

## How the public repositories are produced

- Development happens in a private repository. The public repository receives a reviewed
  snapshot of `main` with a new history: the private history is never pushed.
- IrisOpenVideoLib is generated with `python tools/build_iris_package.py OUT_DIR`, which
  copies the camera modules from `localcamhub_app/cameras/` into the package `iris`,
  drops the optional vendor SDK adapter
  and keeps only tests that need no LocalCamHub module. The generated tree has Python
  tests in `tests/` and their reference data in `tests/fixtures/`.

## Checklist before every public update

- `python tools/check_public_tree.py` passes: no runtime files, keys, development paths,
  development LAN addresses, site camera names or internal names.
- Python and JavaScript tests pass; the library tests pass in the generated tree.
- Only fake examples are tracked. No executable, vendor SDK, camera recording, real
  configuration, browser profile, setup code or private certificate key.
- License notices are consistent: LocalCamHub GPL-3.0-only with the HCNetSDK permission
  (LICENSE, HCNetSDK-EXCEPTION.txt, NOTICE); IrisOpenVideoLib Apache-2.0 with the
  pyEzvizApi attribution.

## Vendor SDK

The official Hikvision HCNetSDK is optional (`"hikvision_backend": "sdk"` in
`server.json`; default `"native"`). It is never included in either repository. Each
administrator who selects it downloads it from the supplier and accepts the supplier's
terms for that download; see README.md and THIRD_PARTY.md. Vendor-side questions about
the adapter remain open and are listed in THIRD_PARTY.md.

## Still open

- Publishing packages (PyPI) or releases needs the owner's separate instruction.
- Physical camera compatibility is recorded per model in docs/SDK_COVERAGE.md; mocked
  tests cannot prove hardware behavior.
