# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Keep Windows Startup shortcuts and the desktop build entry point working."""

from localcamhub_app.client.avvia_vid import launch


if __name__ == '__main__':
    raise SystemExit(launch())
