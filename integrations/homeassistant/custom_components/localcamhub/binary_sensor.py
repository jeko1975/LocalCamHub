# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Movimento (push), collegamento delle camere e stato del server."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LocalCamHubConfigEntry
from .api import Camera
from .const import SCOPE_DIAGNOSTICS, SCOPE_EVENTS, SIGNAL_EVENT
from .coordinator import LocalCamHubCoordinator, camera_of
from .entity import CameraEntity, ServerEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: LocalCamHubConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data.coordinator
    known: set[str] = set()
    server: list[BinarySensorEntity] = [PushConnected(coordinator)] if SCOPE_EVENTS in coordinator.scopes else []
    if SCOPE_DIAGNOSTICS in coordinator.scopes:
        server.append(EngineReady(coordinator))
    async_add_entities(server)

    @callback
    def add_new() -> None:
        entities: list[BinarySensorEntity] = []
        for camera_id, camera in coordinator.data.cameras.items():
            if camera_id in known:
                continue
            known.add(camera_id)
            entities.append(CameraOnline(coordinator, camera))
            if SCOPE_EVENTS in coordinator.scopes and camera.can("events"):
                entities.append(Motion(coordinator, camera))
            if SCOPE_DIAGNOSTICS in coordinator.scopes:
                entities.append(Recording(coordinator, camera))
        if entities:
            async_add_entities(entities)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class Motion(CameraEntity, BinarySensorEntity):
    """Movimento rilevato da LocalCamHub (un evento per segmento analizzato, quindi con
    qualche decina di secondi di ritardo). Alexa lo vede come sensore di movimento."""

    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(self, coordinator: LocalCamHubCoordinator, camera: Camera) -> None:
        super().__init__(coordinator, camera, "motion")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, SIGNAL_EVENT.format(self.coordinator.config_entry.entry_id), self._event))

    @callback
    def _event(self, kind: str, camera_id: str, *_args) -> None:
        if kind == "motion" and camera_id == self.camera_id:
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.push_connected

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.motion.get(self.camera_id))

    @property
    def extra_state_attributes(self) -> dict:
        return dict(self.coordinator.last_motion.get(self.camera_id, {}))


class CameraOnline(CameraEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: LocalCamHubCoordinator, camera: Camera) -> None:
        super().__init__(coordinator, camera, "online")

    @property
    def is_on(self) -> bool:
        return bool(self.camera and self.camera.online())


class Recording(CameraEntity, BinarySensorEntity):
    """Registrazione continua configurata sull'archivio del gateway per questa camera."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: LocalCamHubCoordinator, camera: Camera) -> None:
        super().__init__(coordinator, camera, "recording")

    def _archive(self) -> dict:
        archive = self.coordinator.data.diagnostics.get("archive")
        return archive if isinstance(archive, dict) else {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._archive())

    @property
    def is_on(self) -> bool:
        archive = self._archive()
        channels = archive.get("continuous_cameras") or []
        return bool(archive.get("continuous_enabled")) and any(camera_of(n) == self.camera_id for n in channels)

    @property
    def extra_state_attributes(self) -> dict:
        channels = self._archive().get("motion_cameras") or []
        return {"motion_analysis": any(camera_of(n) == self.camera_id for n in channels)}


class PushConnected(ServerEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: LocalCamHubCoordinator) -> None:
        super().__init__(coordinator, "event_stream")

    @property
    def is_on(self) -> bool:
        return self.coordinator.push_connected


class EngineReady(ServerEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: LocalCamHubCoordinator) -> None:
        super().__init__(coordinator, "engine")

    @property
    def available(self) -> bool:
        return super().available and "engine" in self.coordinator.data.diagnostics

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.diagnostics.get("engine") == "ok"
