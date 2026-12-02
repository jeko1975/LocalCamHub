# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Targhe riconosciute come entita' evento (solo se attivate nelle opzioni).

La targa e' un dato personale: le entita' nascono solo con l'opzione esplicita e
lo scope 'plates', e il testo della targa non viene scritto nello storico degli stati.
"""
from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LocalCamHubConfigEntry
from .api import Camera
from .const import SIGNAL_EVENT
from .coordinator import LocalCamHubCoordinator
from .entity import CameraEntity

PARALLEL_UPDATES = 0
EVENT_TYPE = "plate_recognized"


async def async_setup_entry(hass: HomeAssistant, entry: LocalCamHubConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data.coordinator
    if not coordinator.plates_enabled:
        return
    known: set[str] = set()

    @callback
    def add_new() -> None:
        new = [PlateEvent(coordinator, camera) for cid, camera in coordinator.data.cameras.items()
               if cid not in known and camera.can("plates")]
        known.update(entity.camera_id for entity in new)
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class PlateEvent(CameraEntity, EventEntity):
    _attr_event_types = [EVENT_TYPE]
    # Lo stato (ora dell'ultima lettura) resta nello storico; testo e affidabilita' no.
    _unrecorded_attributes = frozenset({"plate", "confidence", "event_id"})

    def __init__(self, coordinator: LocalCamHubCoordinator, camera: Camera) -> None:
        super().__init__(coordinator, camera, "plate")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, SIGNAL_EVENT.format(self.coordinator.config_entry.entry_id), self._event))

    @callback
    def _event(self, kind: str, camera_id: str, payload: dict | None = None) -> None:
        if kind != "plate" or camera_id != self.camera_id or not payload:
            return
        self._trigger_event(EVENT_TYPE, {
            "plate": payload["plate"], "confidence": payload["confidence"],
            "event_id": payload["event_id"], "time": payload["time"], "lens": payload["lens"],
        })
        self.async_write_ha_state()
