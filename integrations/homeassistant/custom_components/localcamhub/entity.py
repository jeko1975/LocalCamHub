# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Entita' base: un dispositivo per il gateway e uno per ogni telecamera."""
from __future__ import annotations

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Camera
from .const import DOMAIN, MANUFACTURER
from .coordinator import LocalCamHubCoordinator


def server_device(coordinator: LocalCamHubCoordinator) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.key)},
        manufacturer=MANUFACTURER,
        name="LocalCamHub",
        model="Gateway",
        sw_version=f"API {coordinator.token.get('api_version')}" if coordinator.token.get("api_version") else None,
        configuration_url=coordinator.client.base + "/video.html",
    )


class ServerEntity(CoordinatorEntity[LocalCamHubCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: LocalCamHubCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.key}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = server_device(coordinator)


class CameraEntity(CoordinatorEntity[LocalCamHubCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: LocalCamHubCoordinator, camera: Camera, key: str | None) -> None:
        super().__init__(coordinator)
        self.camera_id = camera.id
        self._attr_unique_id = f"{coordinator.key}_{camera.id}" + (f"_{key}" if key else "")
        if key:
            self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.key}_{camera.id}")},
            manufacturer=camera.provider.capitalize() or MANUFACTURER,
            model=camera.model or None,
            # Il nome del dispositivo e' quello che Alexa e Google usano di default:
            # conviene un nome parlabile in LocalCamHub ("Cancello", "Ingresso").
            name=camera.name,
            via_device_id=dr.async_get_device_id_by_identifier(
                coordinator.hass, (DOMAIN, coordinator.key), config_entry_id=coordinator.config_entry.entry_id),
        )

    @property
    def camera(self) -> Camera | None:
        return self.coordinator.data.cameras.get(self.camera_id) if self.coordinator.data else None

    @property
    def available(self) -> bool:
        return super().available and self.camera is not None
