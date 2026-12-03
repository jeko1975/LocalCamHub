# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Keep the existing source launcher for the LocalCamHub server."""

from localcamhub_app.server.localcamhub import main


if __name__ == '__main__':
    raise SystemExit(main())
