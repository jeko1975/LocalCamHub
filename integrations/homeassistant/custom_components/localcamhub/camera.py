# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Camere: diretta WebRTC tramite il gateway (WHEP v1), istantanee e, se il token lo consente, PTZ."""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import re
import time

import voluptuous as vol

from homeassistant.components.camera import (
    Camera, CameraEntityFeature, RTCIceCandidateInit, WebRTCAnswer, WebRTCCandidate, WebRTCError, WebRTCSendMessage,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LocalCamHubConfigEntry
from .api import Camera as ApiCamera, Forbidden, LocalCamHubError, NotFound, RateLimited
from .const import (
    DOMAIN, PTZ_DIRECTIONS, SCOPE_LIVE, SCOPE_PTZ, SCOPE_SNAPSHOT, SERVICE_PTZ_HOME, SERVICE_PTZ_MOVE,
    SERVICE_PTZ_PRESET, SERVICE_PTZ_STOP, SNAPSHOT_CACHE_SECONDS,
)
from .coordinator import LocalCamHubCoordinator
from .entity import CameraEntity

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0


@dataclass
class _Session:
    offer: str
    url: str | None = None
    pending: list[RTCIceCandidateInit] = field(default_factory=list)
    closed: bool = False


async def async_setup_entry(hass: HomeAssistant, entry: LocalCamHubConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data.coordinator
    known: set[tuple[str, int]] = set()

    @callback
    def add_new() -> None:
        new = []
        for camera in coordinator.data.cameras.values():
            for channel in camera.channels:
                if (camera.id, channel.lens) not in known:
                    known.add((camera.id, channel.lens))
                    new.append(LocalCamHubCamera(coordinator, camera, channel.lens))
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))

    if SCOPE_PTZ in coordinator.scopes:
        # I servizi PTZ esistono solo se il token ha lo scope; ogni camera verifica poi il proprio permesso.
        platform = entity_platform.async_get_current_platform()
        platform.async_register_entity_service(SERVICE_PTZ_MOVE, {
            vol.Required("direction"): vol.In(PTZ_DIRECTIONS),
            vol.Optional("speed", default=0.3): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=1)),
            vol.Optional("duration", default=0.25): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=0.5)),
        }, "async_ptz_move")
        platform.async_register_entity_service(SERVICE_PTZ_STOP, {}, "async_ptz_stop")
        platform.async_register_entity_service(SERVICE_PTZ_HOME, {}, "async_ptz_home")
        platform.async_register_entity_service(SERVICE_PTZ_PRESET, {
            vol.Required("preset"): vol.All(str, vol.Match(r"^[A-Za-z0-9_.:-]{1,128}$")),
        }, "async_ptz_preset")


def candidate_fragment(offer: str, candidate: RTCIceCandidateInit) -> str | None:
    """Frammento SDP per il trickle ICE WHEP (RFC 9725), con ufrag/pwd dell'offerta."""
    ufrag = re.search(r"^a=ice-ufrag:(\S+)", offer, re.M)
    pwd = re.search(r"^a=ice-pwd:(\S+)", offer, re.M)
    if not ufrag or not pwd:
        return None
    lines = [f"a=ice-ufrag:{ufrag.group(1)}", f"a=ice-pwd:{pwd.group(1)}"]
    mids = re.findall(r"^a=mid:(\S+)", offer, re.M)
    mid = candidate.sdp_mid if candidate.sdp_mid is not None else (
        mids[candidate.sdp_m_line_index] if candidate.sdp_m_line_index is not None and candidate.sdp_m_line_index < len(mids) else (mids[0] if mids else "0"))
    lines += ["m=video 9 UDP/TLS/RTP/SAVPF 0", f"a=mid:{mid}"]
    text = candidate.candidate.strip()
    if not text:
        lines.append("a=end-of-candidates")
    else:
        if text.startswith("a="):
            text = text[2:]
        if not text.startswith("candidate:") or "\n" in text or "\r" in text:
            return None
        lines.append("a=" + text)
    return "\r\n".join(lines) + "\r\n"


class LocalCamHubCamera(CameraEntity, Camera):
    """Un'entita' per obiettivo. Diretta nativa WebRTC via gateway: nessun RTSP in LAN."""

    def __init__(self, coordinator: LocalCamHubCoordinator, camera: ApiCamera, lens: int) -> None:
        CameraEntity.__init__(self, coordinator, camera, None if lens == 1 else f"lens{lens}")
        Camera.__init__(self)
        self.lens = lens
        self._sessions: dict[str, _Session] = {}
        self._image: tuple[float, bytes] | None = None
        self._attr_brand = camera.provider.capitalize() or None
        self._attr_model = camera.model or None
        if lens == 1 and len(camera.channels) == 1:
            self._attr_name = None  # nome = nome del dispositivo (la camera in LocalCamHub)
        else:
            channel = camera.channel(lens)
            self._attr_translation_key = None
            self._attr_name = channel.label if channel and channel.label != camera.name else f"Obiettivo {lens}"

    @property
    def supported_features(self) -> CameraEntityFeature:
        camera = self.camera
        if camera and SCOPE_LIVE in self.coordinator.scopes and camera.can("live"):
            return CameraEntityFeature.STREAM
        return CameraEntityFeature(0)

    @property
    def available(self) -> bool:
        return super().available and bool(self.camera and self.camera.online(self.lens))

    @property
    def extra_state_attributes(self) -> dict:
        camera = self.camera
        if not camera:
            return {}
        attrs: dict = {"camera_id": camera.id, "lens": self.lens}
        if camera.can("ptz") and SCOPE_PTZ in self.coordinator.scopes:
            attrs["ptz"] = True
            if camera.presets:
                attrs["presets"] = {p["id"]: p.get("label") or p["id"] for p in camera.presets}
        return attrs

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        camera = self.camera
        if SCOPE_SNAPSHOT not in self.coordinator.scopes or not camera or not camera.can("snapshot"):
            return None
        # Il gateway concede 20 istantanee al minuto per token: si riusa quella recente.
        if self._image and time.monotonic() - self._image[0] < SNAPSHOT_CACHE_SECONDS:
            return self._image[1]
        try:
            image = await self.coordinator.client.snapshot(self.camera_id, self.lens)
        except RateLimited:
            return self._image[1] if self._image else None
        except (Forbidden, NotFound):
            return None
        except LocalCamHubError as exc:
            _LOGGER.debug("Istantanea %s non disponibile: %s", self.camera_id, exc)
            return self._image[1] if self._image else None
        self._image = (time.monotonic(), image)
        return image

    # -- WebRTC nativo -----------------------------------------------------
    async def async_handle_async_webrtc_offer(self, offer_sdp: str, session_id: str,
                                              send_message: WebRTCSendMessage) -> None:
        if SCOPE_LIVE not in self.coordinator.scopes:
            send_message(WebRTCError("forbidden", "Il token non ha lo scope live:view."))
            return
        session = self._sessions[session_id] = _Session(offer_sdp)
        try:
            answer, url = await self.coordinator.client.webrtc_offer(self.camera_id, offer_sdp, self.lens)
        except (Forbidden, NotFound):
            self._sessions.pop(session_id, None)
            send_message(WebRTCError("forbidden", "Il token non consente la diretta di questa telecamera."))
            return
        except LocalCamHubError as exc:
            self._sessions.pop(session_id, None)
            send_message(WebRTCError("webrtc_offer_failed", str(exc)[:200]))
            return
        if session.closed:
            self.hass.async_create_background_task(self.coordinator.client.webrtc_close(url), f"{DOMAIN}_whep_close")
            return
        session.url = url
        send_message(WebRTCAnswer(answer))
        # La risposta WHEP e' completa (candidati gia' inclusi): fine dei candidati subito,
        # cosi' chi non usa il trickle ICE (Alexa RTCSessionController) non aspetta il timeout.
        send_message(WebRTCCandidate(RTCIceCandidateInit("")))
        pending, session.pending = session.pending, []
        for candidate in pending:
            await self._trickle(session, candidate)

    async def async_on_webrtc_candidate(self, session_id: str, candidate: RTCIceCandidateInit) -> None:
        session = self._sessions.get(session_id)
        if session is None:
            return
        if session.url is None:
            session.pending.append(candidate)
            return
        await self._trickle(session, candidate)

    async def _trickle(self, session: _Session, candidate: RTCIceCandidateInit) -> None:
        # Facoltativo: se il gateway rifiuta il frammento, la connessione usa i candidati
        # della risposta e quelli scoperti (peer-reflexive).
        fragment = candidate_fragment(session.offer, candidate)
        if fragment and session.url:
            try:
                await self.coordinator.client.webrtc_candidate(session.url, fragment)
            except LocalCamHubError as exc:
                _LOGGER.debug("Trickle ICE rifiutato: %s", exc)

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        session.closed = True
        if session.url:
            self.hass.async_create_background_task(
                self.coordinator.client.webrtc_close(session.url), f"{DOMAIN}_whep_close")

    async def async_will_remove_from_hass(self) -> None:
        for session_id in list(self._sessions):
            self.close_webrtc_session(session_id)
        await super().async_will_remove_from_hass()

    # -- PTZ -----------------------------------------------------------------
    def _require_ptz(self) -> None:
        camera = self.camera
        if not camera or not camera.can("ptz") or SCOPE_PTZ not in self.coordinator.scopes:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="ptz_not_allowed",
                                         translation_placeholders={"entity": self.entity_id})

    async def _ptz(self, command: dict) -> None:
        self._require_ptz()
        try:
            await self.coordinator.client.ptz(self.camera_id, {**command, "lens": self.lens})
        except (Forbidden, NotFound) as exc:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="ptz_not_allowed",
                                         translation_placeholders={"entity": self.entity_id}) from exc
        except RateLimited as exc:
            raise HomeAssistantError(f"Telecamera occupata, riprovare tra {int(exc.retry_after)} s") from exc
        except LocalCamHubError as exc:
            raise HomeAssistantError(f"Comando PTZ non riuscito: {exc}") from exc

    async def async_ptz_move(self, direction: str, speed: float = 0.3, duration: float = 0.25) -> None:
        await self._ptz({"action": "move", "direction": direction, "speed": speed, "duration": duration})

    async def async_ptz_stop(self) -> None:
        await self._ptz({"action": "stop"})

    async def async_ptz_home(self) -> None:
        await self._ptz({"action": "home"})

    async def async_ptz_preset(self, preset: str) -> None:
        camera = self.camera
        if camera and camera.presets and preset not in {p["id"] for p in camera.presets}:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="unknown_preset",
                                         translation_placeholders={"preset": preset})
        await self._ptz({"action": "preset", "preset": preset})
