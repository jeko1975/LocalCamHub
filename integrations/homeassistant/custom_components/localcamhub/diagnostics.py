# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Diagnostica scaricabile: niente token, segreti, certificati o dati dell'utente del token."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import LocalCamHubConfigEntry
from .const import CONF_CA_PEM, CONF_TOKEN, CONF_WEBHOOK_ID, CONF_WEBHOOK_SECRET

REDACT = {CONF_TOKEN, CONF_CA_PEM, CONF_WEBHOOK_ID, CONF_WEBHOOK_SECRET, "user", "id", "name", "_onvif"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: LocalCamHubConfigEntry) -> dict[str, Any]:
    coordinator = entry.runtime_data.coordinator
    token = {k: v for k, v in coordinator.token.items() if k in ("scopes", "expires", "plates_enabled", "api_version")}
    return {
        "entry": async_redact_data({"data": dict(entry.data), "options": dict(entry.options)}, REDACT),
        "token": token,
        "push_connected": coordinator.push_connected,
        "cameras": [{k: v for k, v in asdict(camera).items() if k != "ptz_info"} | {"ptz": bool(camera.ptz_info)}
                    for camera in coordinator.data.cameras.values()],
        "diagnostics": async_redact_data(coordinator.data.diagnostics, {"webhooks"}),
    }
