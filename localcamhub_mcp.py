# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Keep the existing source launcher for the local MCP client."""

from localcamhub_app.client.localcamhub_mcp import main


if __name__ == '__main__':
    raise SystemExit(main())
