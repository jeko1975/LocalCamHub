# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Entita', eventi push, WebRTC, PTZ, webhook e diagnostica contro il finto server API v1."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from homeassistant.components.camera import CameraEntityFeature, async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from webrtc_models import RTCIceCandidateInit

from custom_components.localcamhub.api import webhook_signature
from custom_components.localcamhub.camera import candidate_fragment
from custom_components.localcamhub.const import (
    CONF_FINGERPRINT, CONF_PLATES, CONF_PUSH, CONF_SERVER_ID, CONF_WEBHOOK_ID, CONF_WEBHOOK_SECRET, DOMAIN, EVENT_PLATE,
)
from custom_components.localcamhub.diagnostics import async_get_config_entry_diagnostics

from .conftest import setup
from .fake_server import ANSWER, JPEG, SERVER_ID, TOKEN, camera

OFFER = ("v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=-\r\nt=0 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
         "a=mid:0\r\na=ice-ufrag:uf1\r\na=ice-pwd:pw1234567890\r\na=recvonly\r\n"
         "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:1\r\na=recvonly\r\n")
SECRET = "whsec_" + "k" * 32


async def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condizione non raggiunta")
        await asyncio.sleep(0.02)


def entity_id(hass, domain, unique_id):
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)


async def test_entities_created(hass, fake, entry_factory):
    entry = entry_factory()
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    ids = {e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    k = SERVER_ID
    assert {f"{k}_cancello", f"{k}_cortile", f"{k}_cancello_motion", f"{k}_cancello_online", f"{k}_cancello_recording",
            f"{k}_archive_free", f"{k}_archive_disk_usage", f"{k}_archive_quota", f"{k}_archive_errors",
            f"{k}_event_stream", f"{k}_engine"} <= set(ids)
    # Niente entita' targhe senza opzione, scope e targhe abilitate sull'utente.
    assert not any(uid.endswith("_plate") for uid in ids)
    cam = hass.states.get(ids[f"{k}_cancello"])
    assert cam.attributes["supported_features"] & CameraEntityFeature.STREAM
    assert cam.attributes["friendly_name"] == "Cancello"
    assert hass.states.get(ids[f"{k}_archive_disk_usage"]).state == "25.0"
    assert hass.states.get(ids[f"{k}_archive_errors"]).attributes["message"] == "Archivio automatico attivo"
    assert hass.states.get(ids[f"{k}_cancello_recording"]).state == STATE_ON
    assert hass.states.get(ids[f"{k}_cortile_recording"]).state == STATE_OFF
    assert hass.states.get(ids[f"{k}_engine"]).state == STATE_ON
    image = await async_get_image(hass, ids[f"{k}_cancello"])
    assert image.content == JPEG
    # Nessun servizio PTZ senza lo scope ptz.
    assert not hass.services.has_service(DOMAIN, "ptz_move")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_multi_lens_and_offline(hass, fake, entry_factory):
    fake.state.cameras.append(camera("doppia", "Doppia", lenses=2))
    fake.state.cameras.append(camera("spenta", "Spenta", ready=False))
    entry = entry_factory()
    await setup(hass, entry)
    first, second = entity_id(hass, "camera", f"{SERVER_ID}_doppia"), entity_id(hass, "camera", f"{SERVER_ID}_doppia_lens2")
    assert first and second
    assert hass.states.get(second).attributes["friendly_name"] == "Doppia Doppia - obiettivo 2"
    assert hass.states.get(entity_id(hass, "camera", f"{SERVER_ID}_spenta")).state == STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, "binary_sensor", f"{SERVER_ID}_spenta_online")).state == STATE_OFF
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_snapshot_cache_under_rate_limit(hass, fake, entry_factory):
    entry = entry_factory()
    await setup(hass, entry)
    cam = entity_id(hass, "camera", f"{SERVER_ID}_cancello")
    assert (await async_get_image(hass, cam)).content == JPEG
    calls = sum(1 for m, p in fake.state.requests if p.endswith("/snapshot"))
    assert (await async_get_image(hass, cam)).content == JPEG
    assert sum(1 for m, p in fake.state.requests if p.endswith("/snapshot")) == calls  # dalla cache
    entity = hass.data["camera"].get_entity(cam)
    entity._image = (entity._image[0] - 60, entity._image[1])
    fake.state.snapshot_limited = True
    assert (await async_get_image(hass, cam)).content == JPEG  # 429: si riusa l'ultima
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_motion_via_event_stream(hass, fake, entry_factory):
    entry = entry_factory(options={"motion_off_delay": 1})
    await setup(hass, entry)
    motion = entity_id(hass, "binary_sensor", f"{SERVER_ID}_cancello_motion")
    await wait_for(lambda: hass.states.get(motion).state == STATE_OFF)
    assert fake.state.stream_types == ["motion"]
    fake.push("motion", {"camera": "cancello", "start": "2026-11-27T05:59:40+00:00", "end": "2026-11-27T06:00:00+00:00"}, "e1")
    await wait_for(lambda: hass.states.get(motion).state == STATE_ON)
    assert hass.states.get(motion).attributes["end"].startswith("2026-11-27T06:00:00")
    fake.push("motion", {"camera": "cancello"}, "e1")  # ripetizione: ignorata
    # Nessun "fine movimento" dal gateway: si spegne dopo il ritardo scelto (1 s).
    await wait_for(lambda: hass.states.get(motion).state == STATE_OFF)
    # Caduta del flusso: sensore non disponibile, poi ripresa da Last-Event-ID.
    await fake.close_streams()
    await wait_for(lambda: hass.states.get(motion).state == STATE_UNAVAILABLE)
    await wait_for(lambda: len(fake.state.last_event_ids) >= 2, timeout=10)
    assert fake.state.last_event_ids[-1] == "e1"
    await wait_for(lambda: hass.states.get(motion).state == STATE_OFF)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_plate_events_opt_in(hass, fake, entry_factory):
    fake.state.scopes.append("plates:read")
    fake.state.plates_enabled = True
    entry = entry_factory(options={CONF_PLATES: True})
    await setup(hass, entry)
    seen = []
    hass.bus.async_listen(EVENT_PLATE, lambda event: seen.append(event.data))
    plate = entity_id(hass, "event", f"{SERVER_ID}_cancello_plate")
    assert plate and not entity_id(hass, "event", f"{SERVER_ID}_cortile_plate")
    await wait_for(lambda: fake.state.stream_open.is_set())
    assert fake.state.stream_types == ["motion,plate"]
    fake.push("plate", {"camera": "cancello", "time": "2026-11-27T06:01:00+00:00", "plate": "AB123CD", "confidence": 0.93,
                        "event_id": 41}, "plate-41")
    fake.push("plate", {"camera": "cortile", "plate": "ZZ999ZZ", "event_id": 42}, "plate-42")  # senza permesso targhe
    await wait_for(lambda: seen)
    await asyncio.sleep(0.2)
    assert len(seen) == 1
    assert seen[0]["plate"] == "AB123CD" and seen[0]["camera"] == "cancello" and seen[0]["event_id"] == "41"
    assert seen[0]["time"].startswith("2026-11-27T06:01")
    state = hass.states.get(plate)
    assert state.attributes["event_type"] == "plate_recognized" and state.attributes["plate"] == "AB123CD"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_plates_need_user_permission(hass, fake, entry_factory):
    fake.state.scopes.append("plates:read")
    fake.state.plates_enabled = False  # targhe non abilitate sull'utente del token
    entry = entry_factory(options={CONF_PLATES: True})
    await setup(hass, entry)
    await wait_for(lambda: fake.state.stream_open.is_set())
    assert fake.state.stream_types == ["motion"]
    assert not entity_id(hass, "event", f"{SERVER_ID}_cancello_plate")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_ptz_services(hass, fake, entry_factory):
    fake.state.scopes.append("ptz")
    entry = entry_factory()
    await setup(hass, entry)
    gate = entity_id(hass, "camera", f"{SERVER_ID}_cancello")
    yard = entity_id(hass, "camera", f"{SERVER_ID}_cortile")
    await wait_for(lambda: "presets" in hass.states.get(gate).attributes)
    assert hass.states.get(gate).attributes["presets"] == {"1": "Ingresso", "2": "Strada"}
    await hass.services.async_call(DOMAIN, "ptz_move", {"entity_id": gate, "direction": "left", "speed": 0.5}, blocking=True)
    await hass.services.async_call(DOMAIN, "ptz_preset", {"entity_id": gate, "preset": "2"}, blocking=True)
    await hass.services.async_call(DOMAIN, "ptz_home", {"entity_id": gate}, blocking=True)
    await hass.services.async_call(DOMAIN, "ptz_stop", {"entity_id": gate}, blocking=True)
    assert fake.state.ptz == [
        {"camera": "cancello", "action": "move", "direction": "left", "speed": 0.5, "duration": 0.25, "lens": 1},
        {"camera": "cancello", "action": "preset", "preset": "2", "lens": 1},
        {"camera": "cancello", "action": "home", "lens": 1},
        {"camera": "cancello", "action": "stop", "lens": 1},
    ]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "ptz_stop", {"entity_id": yard}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "ptz_preset", {"entity_id": gate, "preset": "9"}, blocking=True)
    assert len(fake.state.ptz) == 4
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_native_webrtc(hass, fake, entry_factory):
    entry = entry_factory()
    await setup(hass, entry)
    entity = hass.data["camera"].get_entity(entity_id(hass, "camera", f"{SERVER_ID}_cancello"))
    messages = []
    await entity.async_handle_async_webrtc_offer(OFFER, "sess-1", messages.append)
    assert [m.as_dict()["type"] for m in messages] == ["answer", "candidate"] and messages[0].answer == ANSWER
    assert messages[1].candidate.candidate == ""  # fine dei candidati: risposta WHEP gia' completa
    assert fake.state.offers == [OFFER]  # audio recvonly accettato dal gateway
    await entity.async_on_webrtc_candidate("sess-1", RTCIceCandidateInit("candidate:1 1 udp 2122 192.168.1.5 50000 typ host", sdp_mid="0"))
    assert "a=candidate:1 1 udp 2122 192.168.1.5 50000 typ host" in fake.state.patches[0]
    assert "a=ice-ufrag:uf1" in fake.state.patches[0]
    entity.close_webrtc_session("sess-1")
    await wait_for(lambda: fake.state.deleted)  # chiusura in un task in background
    assert len(fake.state.deleted) == 1 and not fake.state.sessions
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_webrtc_without_live_scope(hass, fake, entry_factory):
    fake.state.scopes.remove("live:view")
    entry = entry_factory()
    await setup(hass, entry)
    cam = entity_id(hass, "camera", f"{SERVER_ID}_cancello")
    assert not hass.states.get(cam).attributes["supported_features"] & CameraEntityFeature.STREAM
    entity = hass.data["camera"].get_entity(cam)
    messages = []
    await entity.async_handle_async_webrtc_offer(OFFER, "sess-x", messages.append)
    assert messages[0].as_dict()["type"] == "error" and messages[0].code == "forbidden"
    assert fake.state.offers == []
    assert await hass.config_entries.async_unload(entry.entry_id)


def test_candidate_fragment_rejects_injection():
    good = candidate_fragment(OFFER, RTCIceCandidateInit("candidate:1 1 udp 1 10.0.0.2 9 typ host", sdp_m_line_index=0))
    assert good.endswith("a=candidate:1 1 udp 1 10.0.0.2 9 typ host\r\n") and "a=mid:0" in good
    assert candidate_fragment(OFFER, RTCIceCandidateInit("")).endswith("a=end-of-candidates\r\n")
    assert candidate_fragment(OFFER, RTCIceCandidateInit("candidate:1 1 udp 1 10.0.0.2 9 typ host\r\na=evil", sdp_mid="0")) is None
    assert candidate_fragment("v=0\r\n", RTCIceCandidateInit("candidate:1 1 udp 1 1.1.1.1 9 typ host", sdp_mid="0")) is None


async def test_webhook_push(hass, fake, entry_factory, hass_client_no_auth):
    entry = entry_factory(options={CONF_PUSH: "webhook", CONF_WEBHOOK_ID: "wh-test", CONF_WEBHOOK_SECRET: SECRET})
    await setup(hass, entry)
    client = await hass_client_no_auth()
    motion = entity_id(hass, "binary_sensor", f"{SERVER_ID}_cancello_motion")
    assert hass.states.get(motion).state == STATE_OFF
    # Corpo e firma come api_v1: {"id","webhook","type","created","event":{...}}, X-LocalCamHub-Signature: v1=...
    body = json.dumps({"id": "d1", "webhook": "wh1", "type": "motion", "created": "2026-11-27T06:00:01Z",
                       "event": {"id": "e9", "type": "motion", "camera": "cancello", "lens": "1",
                                 "start": "2026-11-27T05:59:30Z", "end": "2026-11-27T06:00:00Z"}}).encode()
    ts = str(int(time.time()))
    headers = {"X-LocalCamHub-Timestamp": ts, "X-LocalCamHub-Event": "motion", "X-LocalCamHub-Delivery": "d1"}
    response = await client.post("/api/webhook/wh-test", data=body,
                                 headers={**headers, "X-LocalCamHub-Signature": webhook_signature("whsec_altro", ts, body)})
    assert response.status == 401
    assert hass.states.get(motion).state == STATE_OFF
    response = await client.post("/api/webhook/wh-test", data=body,
                                 headers={**headers, "X-LocalCamHub-Signature": webhook_signature(SECRET, ts, body)})
    assert response.status == 204
    assert hass.states.get(motion).state == STATE_ON
    assert fake.state.last_event_ids == []  # in modalita' webhook non si apre il flusso SSE
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_certificate_change_raises_repair(hass, fake, entry_factory):
    entry = entry_factory(**{CONF_FINGERPRINT: "00" * 32})
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"tls_mismatch_{entry.entry_id}")
    assert fake.state.requests == []  # il token non e' mai partito
    await hass.config_entries.async_unload(entry.entry_id)


async def test_server_identity_change_raises_repair(hass, fake, entry_factory):
    entry = entry_factory(**{CONF_SERVER_ID: "e" * 32})
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"server_changed_{entry.entry_id}")
    await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_redacted(hass, fake, entry_factory):
    entry = entry_factory(options={CONF_WEBHOOK_SECRET: SECRET})
    await setup(hass, entry)
    data = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(data, default=str)
    assert TOKEN not in text and SECRET not in text and '"casa"' not in text
    assert data["token"]["scopes"] and data["diagnostics"]["api"]["webhooks"] == "**REDACTED**"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_alexa_echo_show_negotiation(hass, fake, entry_factory):
    """Echo Show via Alexa (HA >= 2026.11): risposta completa con candidato IPv4, senza attese."""
    handlers = pytest.importorskip("homeassistant.components.alexa.handlers")
    if not hasattr(handlers, "_async_get_webrtc_answer"):
        pytest.skip("Home Assistant senza Alexa RTCSessionController")
    entry = entry_factory()
    await setup(hass, entry)
    entity = hass.data["camera"].get_entity(entity_id(hass, "camera", f"{SERVER_ID}_cancello"))
    started = time.monotonic()
    answer = await handlers._async_get_webrtc_answer(hass, entity, OFFER, "alexa-1")
    assert time.monotonic() - started < 1  # niente attesa del timeout di raccolta candidati
    assert "a=candidate:1 1 UDP 2015363327 192.168.1.200 8189 typ host" in answer
    entity.close_webrtc_session("alexa-1")
    await wait_for(lambda: fake.state.deleted)
    assert await hass.config_entries.async_unload(entry.entry_id)
