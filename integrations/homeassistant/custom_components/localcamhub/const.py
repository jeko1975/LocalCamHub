# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Costanti dell'integrazione Home Assistant di LocalCamHub."""
from datetime import timedelta

DOMAIN = "localcamhub"
MANUFACTURER = "LocalCamHub"

CONF_URL = "url"
CONF_TOKEN = "token"
CONF_TLS_MODE = "tls_mode"
CONF_FINGERPRINT = "fingerprint"
CONF_CA_PEM = "ca_pem"
CONF_PUSH = "push"
CONF_WEBHOOK_ID = "webhook_id"
CONF_WEBHOOK_SECRET = "webhook_secret"
CONF_PLATES = "plates"
CONF_MOTION_OFF_DELAY = "motion_off_delay"

TLS_FINGERPRINT = "fingerprint"
TLS_CERTIFICATE = "certificate"

PUSH_SSE = "sse"
PUSH_WEBHOOK = "webhook"
PUSH_POLLING = "polling"

DEFAULT_MOTION_OFF_DELAY = 30
POLL_INTERVAL = timedelta(seconds=60)
RECONNECT_MIN = 2
RECONNECT_MAX = 120

# Scope del token API v1 (docs/API.md del gateway).
SCOPE_CAMERAS = "cameras:read"
SCOPE_SNAPSHOT = "snapshot"
SCOPE_LIVE = "live:view"
SCOPE_EVENTS = "events:read"
SCOPE_PLATES = "plates:read"
SCOPE_PTZ = "ptz"
SCOPE_DIAGNOSTICS = "diagnostics:read"

CONF_SERVER_ID = "server_id"
SNAPSHOT_CACHE_SECONDS = 10
PTZ_DIRECTIONS = ("up", "down", "left", "right", "up_left", "up_right", "down_left", "down_right", "zoom_in", "zoom_out")

EVENT_PLATE = f"{DOMAIN}_plate"
EVENT_MOTION = f"{DOMAIN}_motion"
SIGNAL_EVENT = f"{DOMAIN}_event_{{}}"

SERVICE_PTZ_MOVE = "ptz_move"
SERVICE_PTZ_STOP = "ptz_stop"
SERVICE_PTZ_PRESET = "ptz_preset"
SERVICE_PTZ_HOME = "ptz_home"

PLATFORMS = ["binary_sensor", "camera", "event", "sensor"]
