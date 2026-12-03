# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Hikvision/EZVIZ backend chosen by the server administrator: native protocol or official SDK.

The default is 'native': the IrisOpenVideoLib Python protocol, no vendor DLL. 'sdk' routes internal
settings and the microSD download through the official HCNetSDK, which the administrator
installs separately in the data folder `sdk/` (it is never bundled). The choice is made only by
whoever starts the server, through `server.json` ("hikvision_backend") or the environment
variable below; no HTTP route, request field or worker message can change it. microSD search,
PTZ, snapshots and live video do not depend on it.
"""
import os

ENVIRONMENT='LOCALCAMHUB_HIKVISION_BACKEND'
CHOICES=('native','sdk')
DEFAULT='native'

def validate(value):
    """Return a valid backend name; None or an empty string mean the default."""
    if value is None or value=='':return DEFAULT
    if not isinstance(value,str) or value not in CHOICES:
        raise ValueError('hikvision_backend must be "native" or "sdk".')
    return value

def hikvision():
    """Backend of this process, read from the environment set at server start."""
    return validate(os.environ.get(ENVIRONMENT))

def configure(config):
    """Apply server.json to this process and to the workers it starts; returns the choice."""
    choice=validate(config.get('hikvision_backend'))
    os.environ[ENVIRONMENT]=choice
    return choice
