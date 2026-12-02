# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Stato condiviso: elenco camere e diagnostica (polling lento) + eventi push."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import logging
import random
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AuthError, Camera, Event, Forbidden, LocalCamHubClient, LocalCamHubError, RateLimited, TlsError
from .const import (
    CONF_MOTION_OFF_DELAY, CONF_PLATES, DEFAULT_MOTION_OFF_DELAY, DOMAIN, EVENT_MOTION, EVENT_PLATE,
    POLL_INTERVAL, RECONNECT_MAX, RECONNECT_MIN, SCOPE_DIAGNOSTICS, SCOPE_PLATES, SCOPE_PTZ, SIGNAL_EVENT,
)

_LOGGER = logging.getLogger(__name__)
CHANNEL_PREFIX = "cam-ip-"


@dataclass
class HubState:
    cameras: dict[str, Camera] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)


def parse_time(value: Any) -> datetime:
    if isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed:
            return dt_util.as_utc(parsed) if parsed.tzinfo else dt_util.as_utc(parsed.replace(tzinfo=dt_util.UTC))
    return dt_util.utcnow()


def camera_of(channel: Any) -> str | None:
    """'cam-ip-<camera>-<obiettivo>' -> '<camera>' (nomi dei canali nella diagnostica)."""
    if not isinstance(channel, str) or not channel.startswith(CHANNEL_PREFIX):
        return None
    camera, _, lens = channel[len(CHANNEL_PREFIX):].rpartition("-")
    return camera if camera and lens.isdigit() else None


class LocalCamHubCoordinator(DataUpdateCoordinator[HubState]):
    """Elenco camere/diagnostica via polling; movimento e targhe via push."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: LocalCamHubClient, token: dict[str, Any]) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=POLL_INTERVAL)
        self.client = client
        self.token = token
        # Chiave stabile per dispositivi ed entita': il server_id al momento della
        # configurazione (lato gateway cambia se si rigenera il certificato).
        self.key: str = entry.unique_id or token["server_id"]
        self.scopes: set[str] = {s for s in token.get("scopes", []) if isinstance(s, str)}
        self.motion: dict[str, bool] = {}
        self.last_motion: dict[str, dict[str, Any]] = {}
        self.push_connected = False
        self.last_event_id: str | None = None
        self._seen: deque[str] = deque(maxlen=1024)
        self._motion_timers: dict[str, CALLBACK_TYPE] = {}
        self._ptz_loaded: set[str] = set()

    @property
    def plates_enabled(self) -> bool:
        """Targhe solo con scope plates:read, targhe abilitate sull'utente del token e opzione esplicita."""
        return (SCOPE_PLATES in self.scopes and bool(self.token.get("plates_enabled"))
                and bool(self.config_entry.options.get(CONF_PLATES, False)))

    @property
    def event_types(self) -> tuple[str, ...]:
        return ("motion", "plate") if self.plates_enabled else ("motion",)

    @property
    def motion_off_delay(self) -> int:
        return int(self.config_entry.options.get(CONF_MOTION_OFF_DELAY, DEFAULT_MOTION_OFF_DELAY))

    async def _async_update_data(self) -> HubState:
        previous = self.data.cameras if self.data else {}
        try:
            cameras = await self.client.cameras()
            diagnostics: dict[str, Any] = {}
            if SCOPE_DIAGNOSTICS in self.scopes:
                try:
                    diagnostics = await self.client.diagnostics()
                except (Forbidden, RateLimited):
                    diagnostics = self.data.diagnostics if self.data else {}
        except AuthError as exc:
            raise ConfigEntryAuthFailed(str(exc)) from exc
        except TlsError as exc:
            raise UpdateFailed(f"Certificato del server non corrispondente: {exc}") from exc
        except LocalCamHubError as exc:
            raise UpdateFailed(str(exc)) from exc
        for camera in cameras:
            if camera.id in previous:
                camera.ptz_info = previous[camera.id].ptz_info
        return HubState({camera.id: camera for camera in cameras}, diagnostics)

    async def async_load_ptz(self) -> None:
        """Capacita' PTZ e preset (interroga la camera): una volta per camera, in background."""
        if SCOPE_PTZ not in self.scopes or not self.data:
            return
        for camera in list(self.data.cameras.values()):
            if camera.id in self._ptz_loaded or not camera.can("ptz") or not camera.online():
                continue
            self._ptz_loaded.add(camera.id)
            try:
                camera.ptz_info = await self.client.ptz_info(camera.id)
            except RateLimited:
                self._ptz_loaded.discard(camera.id)  # si riprova al prossimo aggiornamento
                continue
            except LocalCamHubError as exc:
                _LOGGER.debug("PTZ di %s non disponibile: %s", camera.id, exc)
                continue
            self.async_update_listeners()

    # -- eventi push -------------------------------------------------------
    @callback
    def set_push_connected(self, value: bool) -> None:
        if value != self.push_connected:
            self.push_connected = value
            self.async_update_listeners()

    @callback
    def handle_event(self, event: Event) -> None:
        if event.id:
            if event.id in self._seen:
                return  # ripetizione (riconnessione SSE o webhook ripetuto)
            self._seen.append(event.id)
            self.last_event_id = event.id
        data = event.data
        camera_id = data.get("camera")
        if not isinstance(camera_id, str):
            return
        if event.type == "motion":
            self._motion(camera_id, data)
        elif event.type == "plate":
            self._plate(camera_id, data)

    def _signal(self, *args: Any) -> None:
        async_dispatcher_send(self.hass, SIGNAL_EVENT.format(self.config_entry.entry_id), *args)

    def _motion(self, camera_id: str, data: dict[str, Any]) -> None:
        """Un evento per segmento con movimento: acceso all'arrivo, spento dopo il ritardo scelto."""
        if timer := self._motion_timers.pop(camera_id, None):
            timer()
        self.last_motion[camera_id] = {
            "start": parse_time(data.get("start") or data.get("time")).isoformat(),
            "end": parse_time(data.get("end") or data.get("time")).isoformat(),
            "lens": str(data.get("lens") or "1"),
        }
        # callback(): il timer gira nel ciclo eventi, non in un thread dell'executor.
        self._motion_timers[camera_id] = async_call_later(
            self.hass, self.motion_off_delay, callback(lambda _now, cam=camera_id: self._motion_expired(cam)))
        if not self.motion.get(camera_id):
            self.motion[camera_id] = True
            self.hass.bus.async_fire(EVENT_MOTION, {"camera": camera_id, "active": True, **self.last_motion[camera_id]})
        self._signal("motion", camera_id)

    @callback
    def _motion_expired(self, camera_id: str) -> None:
        self._motion_timers.pop(camera_id, None)
        if self.motion.get(camera_id):
            self.motion[camera_id] = False
            self.hass.bus.async_fire(EVENT_MOTION, {"camera": camera_id, "active": False})
            self._signal("motion", camera_id)

    def _plate(self, camera_id: str, data: dict[str, Any]) -> None:
        if not self.plates_enabled:
            return
        camera = self.data.cameras.get(camera_id) if self.data else None
        if camera is None or not camera.can("plates"):
            return
        plate = data.get("plate")
        if not isinstance(plate, str) or not plate or len(plate) > 32:
            return
        confidence = data.get("confidence")
        payload = {
            "camera": camera_id,
            "camera_name": camera.name,
            "lens": str(data.get("lens") or "1"),
            "time": parse_time(data.get("time")).isoformat(),
            "plate": plate,
            "confidence": confidence if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else None,
            "event_id": str(data.get("event_id") or ""),
        }
        self.hass.bus.async_fire(EVENT_PLATE, payload)
        self._signal("plate", camera_id, payload)

    @callback
    def shutdown_push(self) -> None:
        for timer in self._motion_timers.values():
            timer()
        self._motion_timers.clear()


async def run_event_stream(hass: HomeAssistant, entry: ConfigEntry, coordinator: LocalCamHubCoordinator) -> None:
    """Ciclo SSE con ripresa da Last-Event-ID e attesa crescente tra i tentativi."""
    delay = RECONNECT_MIN

    @callback
    def opened() -> None:
        coordinator.set_push_connected(True)
        # Dopo una disconnessione l'elenco camere puo' essere cambiato.
        hass.async_create_task(coordinator.async_request_refresh())

    while True:
        wait = delay
        try:
            async for event in coordinator.client.events(coordinator.last_event_id, opened, coordinator.event_types):
                delay = RECONNECT_MIN
                coordinator.handle_event(event)
            # Il gateway chiude il flusso anche quando il token viene revocato: la
            # riconnessione lo scopre (401) e chiede un nuovo token.
            _LOGGER.debug("Flusso eventi chiuso dal server, riconnessione")
        except asyncio.CancelledError:
            coordinator.set_push_connected(False)
            raise
        except AuthError:
            coordinator.set_push_connected(False)
            entry.async_start_reauth(hass)
            return
        except Forbidden:
            coordinator.set_push_connected(False)
            _LOGGER.warning("Il token non consente il flusso eventi: niente aggiornamenti push")
            return
        except RateLimited as exc:
            wait = exc.retry_after
        except LocalCamHubError as exc:
            _LOGGER.debug("Flusso eventi interrotto: %s", exc)
        coordinator.set_push_connected(False)
        await asyncio.sleep(wait + random.uniform(0, wait / 4))
        delay = min(delay * 2, RECONNECT_MAX)
