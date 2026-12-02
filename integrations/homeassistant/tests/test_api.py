# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Client API v1: TLS fissato, errori JSON, webhook firmati, Location WHEP."""
from __future__ import annotations

import json
import time

import aiohttp
import pytest

from custom_components.localcamhub import api
from custom_components.localcamhub.api import (
    AuthError, Forbidden, LocalCamHubClient, LocalCamHubError, NotFound, RateLimited, TlsError, fetch_server_certificate,
    normalize_fingerprint, normalize_url, parse_event, verify_webhook, webhook_signature,
)

from .fake_server import ANSWER, JPEG, SERVER_ID, TOKEN, FakeLocalCamHub, camera, make_certificate

OFFER = ("v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=-\r\nt=0 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:0\r\na=recvonly\r\n"
         "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:1\r\na=recvonly\r\n")


def test_normalize_url():
    assert normalize_url("https://192.168.1.200:9443/") == "https://192.168.1.200:9443"
    assert normalize_url("https://cam.lan") == "https://cam.lan"
    for bad in ("http://192.168.1.200:9443", "https://u:p@host", "https://host/api", "https://host?x=1", "ftp://x", ""):
        with pytest.raises(ValueError):
            normalize_url(bad)


def test_fingerprint_formats():
    value = "ab" * 32
    assert normalize_fingerprint(":".join(["AB"] * 32)) == value
    assert normalize_fingerprint("SHA256=" + value.upper()) == value
    with pytest.raises(ValueError):
        normalize_fingerprint("ab" * 31)


def test_tls_is_mandatory():
    with pytest.raises(ValueError):
        LocalCamHubClient(None, "https://h", "t")
    with pytest.raises(ValueError):
        LocalCamHubClient(None, "https://h", "t", fingerprint="ab" * 32, ca_pem="x")
    with pytest.raises(ValueError):
        LocalCamHubClient(None, "https://h", "t", ca_pem="-----BEGIN CERTIFICATE-----\nxx\n-----END CERTIFICATE-----\n")


def test_webhook_signature_matches_gateway_format():
    body = b'{"id":"d1","webhook":"wh1","type":"motion","created":"x","event":{"id":"e1","type":"motion","camera":"c"}}'
    now = time.time()
    ts = str(int(now))
    sig = webhook_signature("whsec_segreto", ts, body)
    assert sig.startswith("v1=") and len(sig) == 67
    assert verify_webhook("whsec_segreto", ts, body, sig, now=now)
    assert not verify_webhook("whsec_altro", ts, body, sig, now=now)
    assert not verify_webhook("whsec_segreto", ts, body + b" ", sig, now=now)
    assert not verify_webhook("whsec_segreto", ts, body, "sha256=" + sig[3:], now=now)
    old = str(int(now) - 3600)
    assert not verify_webhook("whsec_segreto", old, body, webhook_signature("whsec_segreto", old, body), now=now)
    assert not verify_webhook("", ts, body, sig, now=now)
    event = parse_event("motion", body.decode(), "d1")
    assert (event.id, event.type, event.data["camera"]) == ("e1", "motion", "c")


def test_session_location_must_stay_on_server():
    client = LocalCamHubClient(None, "https://192.168.1.200:9443", "t", fingerprint="ab" * 32)
    assert client._session_url("/api/v1/webrtc/s1") == "https://192.168.1.200:9443/api/v1/webrtc/s1"
    for bad in ("https://evil.example/api/v1/webrtc/s1", "/api/v1/other/s1", "//evil/api/v1/webrtc/s1",
                "/api/v1/webrtc/s1?x=1", "http://192.168.1.200:9443/api/v1/webrtc/s1", "/api/v1/webrtc/a/b"):
        with pytest.raises(LocalCamHubError):
            client._session_url(bad)


def test_camera_parse():
    cam = api.Camera.parse(camera("a", "Ingresso", lenses=2, ready=None, ptz=True))
    assert cam.name == "Ingresso" and [c.lens for c in cam.channels] == [1, 2]
    assert not cam.online()  # ready sconosciuto: non risulta collegata
    assert cam.can("ptz") and cam.can("live") and not cam.can("settings")
    cam = api.Camera.parse({"id": "b", "label": "Retro", "lenses": 1, "channels": [{"lens": 1, "ready": True}], "enabled": False})
    assert not cam.online()  # disabilitata
    with pytest.raises(LocalCamHubError):
        api.Camera.parse({"label": "senza id"})


@pytest.fixture
async def server(socket_enabled):
    fake = FakeLocalCamHub()
    await fake.start()
    yield fake
    await fake.stop()


async def test_fingerprint_pinning(server):
    async with aiohttp.ClientSession() as session:
        client = LocalCamHubClient(session, server.url, TOKEN, fingerprint=server.fingerprint)
        token = await client.token()
        assert token["server_id"] == SERVER_ID and "cameras:read" in token["scopes"]
        assert [c.id for c in await client.cameras()] == ["cancello", "cortile"]
        assert await client.snapshot("cancello") == JPEG


async def test_wrong_fingerprint_never_sends_token(server):
    async with aiohttp.ClientSession() as session:
        client = LocalCamHubClient(session, server.url, TOKEN, fingerprint="00" * 32)
        with pytest.raises(TlsError):
            await client.token()
    assert server.state.requests == []


async def test_certificate_as_trust_root(server):
    async with aiohttp.ClientSession() as session:
        good = LocalCamHubClient(session, server.url, TOKEN, ca_pem=server.cert_pem.decode())
        assert (await good.token())["scopes"]
        other, _ = make_certificate()
        bad = LocalCamHubClient(session, server.url, TOKEN, ca_pem=other.decode())
        before = len(server.state.requests)
        with pytest.raises(TlsError):
            await bad.token()
        assert len(server.state.requests) == before
        # Certificato giusto ma nome diverso da quello del certificato: rifiutato.
        wrong_host = LocalCamHubClient(session, f"https://localhost:{server.port}", TOKEN, ca_pem=server.cert_pem.decode())
        with pytest.raises(TlsError):
            await wrong_host.token()


async def test_fetch_server_certificate(server):
    fingerprint, pem = await fetch_server_certificate(server.url)
    assert fingerprint == server.fingerprint and "BEGIN CERTIFICATE" in pem
    assert server.state.requests == []


async def test_json_errors_are_typed(server):
    async with aiohttp.ClientSession() as session:
        bad = LocalCamHubClient(session, server.url, "sbagliato", fingerprint=server.fingerprint)
        with pytest.raises(AuthError):
            await bad.token()
        client = LocalCamHubClient(session, server.url, TOKEN, fingerprint=server.fingerprint)
        with pytest.raises(Forbidden) as caught:
            await client.ptz("cancello", {"action": "stop", "lens": 1})  # manca lo scope ptz
        assert caught.value.code == "insufficient_scope"
        with pytest.raises(NotFound):
            await client.snapshot("inesistente")
        server.state.snapshot_limited = True
        with pytest.raises(RateLimited) as limited:
            await client.snapshot("cancello")
        assert limited.value.retry_after == 7
    assert all("Origin" not in h for h in server.state.auth_headers if h)


async def test_whep_roundtrip(server):
    async with aiohttp.ClientSession() as session:
        client = LocalCamHubClient(session, server.url, TOKEN, fingerprint=server.fingerprint)
        answer, url = await client.webrtc_offer("cancello", OFFER)
        assert answer == ANSWER and "/api/v1/webrtc/" in url
        assert await client.webrtc_candidate(url, "a=candidate:1 1 udp 1 1.2.3.4 5 typ host\r\n")
        await client.webrtc_close(url)
        await client.webrtc_close(url)  # gia' chiusa: 404 ignorato
        # Offerta che invierebbe audio: il gateway la rifiuta (solo ricezione).
        with pytest.raises(Forbidden):
            await client.webrtc_offer("cancello", OFFER.replace("a=mid:1\r\na=recvonly", "a=mid:1\r\na=sendrecv"))
    assert len(server.state.deleted) == 1


async def test_event_stream(server):
    opened = []
    async with aiohttp.ClientSession() as session:
        client = LocalCamHubClient(session, server.url, TOKEN, fingerprint=server.fingerprint)
        server.push("motion", {"camera": "cancello", "start": "2026-11-27T05:59:00+00:00", "end": "2026-11-27T06:00:00+00:00"}, "7")
        stream = client.events("6", lambda: opened.append(True))
        event = await anext(stream)
        assert (event.id, event.type, event.data["camera"]) == ("7", "motion", "cancello")
        assert opened == [True] and server.state.last_event_ids == ["6"] and server.state.stream_types == ["motion"]
        await stream.aclose()
        # Eventi targa senza scope plates:read: 403 dal gateway.
        with pytest.raises(Forbidden):
            await anext(client.events(None, None, ("motion", "plate")))
    assert json.loads(json.dumps(event.data))["end"].endswith("06:00:00+00:00")
