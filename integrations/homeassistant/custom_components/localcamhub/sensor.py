# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Diagnostica dell'archivio (scope diagnostics:read, GET /api/v1/diagnostics)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfInformation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LocalCamHubConfigEntry
from .const import SCOPE_DIAGNOSTICS
from .coordinator import LocalCamHubCoordinator
from .entity import ServerEntity

PARALLEL_UPDATES = 0


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def _storage(archive: dict) -> dict:
    storage = archive.get("storage")
    return storage if isinstance(storage, dict) else {}


def _disk_usage(archive: dict) -> float | None:
    total, free = _number(_storage(archive).get("total_bytes")), _number(_storage(archive).get("free_bytes"))
    return round((total - free) * 100 / total, 1) if total and free is not None and free <= total else None


def _errors(archive: dict) -> float | None:
    state = archive.get("state")
    return _number(state.get("errors")) if isinstance(state, dict) else None


@dataclass(frozen=True, kw_only=True)
class ArchiveDescription(SensorEntityDescription):
    value: Callable[[dict], Any]


SENSORS = (
    ArchiveDescription(key="archive_free", translation_key="archive_free",
                       device_class=SensorDeviceClass.DATA_SIZE, state_class=SensorStateClass.MEASUREMENT,
                       native_unit_of_measurement=UnitOfInformation.BYTES,
                       suggested_unit_of_measurement=UnitOfInformation.GIGABYTES, suggested_display_precision=1,
                       value=lambda a: _number(_storage(a).get("free_bytes"))),
    ArchiveDescription(key="archive_disk_usage", translation_key="archive_disk_usage",
                       state_class=SensorStateClass.MEASUREMENT, native_unit_of_measurement=PERCENTAGE,
                       value=_disk_usage),
    ArchiveDescription(key="archive_quota", translation_key="archive_quota", entity_category=EntityCategory.DIAGNOSTIC,
                       device_class=SensorDeviceClass.DATA_SIZE, native_unit_of_measurement=UnitOfInformation.GIGABYTES,
                       suggested_display_precision=0, value=lambda a: _number(a.get("live_max_gb"))),
    ArchiveDescription(key="archive_errors", translation_key="archive_errors", entity_category=EntityCategory.DIAGNOSTIC,
                       state_class=SensorStateClass.MEASUREMENT, value=_errors),
)


async def async_setup_entry(hass: HomeAssistant, entry: LocalCamHubConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data.coordinator
    if SCOPE_DIAGNOSTICS in coordinator.scopes:
        async_add_entities(ArchiveSensor(coordinator, description) for description in SENSORS)


class ArchiveSensor(ServerEntity, SensorEntity):
    entity_description: ArchiveDescription

    def __init__(self, coordinator: LocalCamHubCoordinator, description: ArchiveDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def _archive(self) -> dict:
        archive = self.coordinator.data.diagnostics.get("archive")
        return archive if isinstance(archive, dict) and archive.get("configured") else {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._archive) and self.native_value is not None

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self._archive)

    @property
    def extra_state_attributes(self) -> dict:
        if self.entity_description.key != "archive_errors":
            return {}
        state = self._archive.get("state")
        message = state.get("message") if isinstance(state, dict) else None
        return {"message": message} if isinstance(message, str) else {}
