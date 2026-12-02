# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Finto server API v1 di LocalCamHub per i test: TLS reale su 127.0.0.1, dati finti.

Imita docs/API.md e docs/openapi-v1.json del ramo api-mcp (forme delle risposte di
api_v1.py, errori JSON, scope, regole SDP della WHEP). Nessuna camera, nessun server reale.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import secrets
import ssl
import tempfile
from typing import Any

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

TOKEN = "lch_tok1_" + "s" * 32
SERVER_ID = "0123456789abcdef0123456789abcdef"
JPEG = b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9"
ANSWER = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:0\r\na=sendonly\r\n"
          "a=candidate:1 1 UDP 2015363327 192.168.1.200 8189 typ host\r\na=end-of-candidates\r\n"
          "m=audio 0 UDP/TLS/RTP/SAVPF 0\r\na=mid:1\r\na=inactive\r\n")
DIRECTIONS = ("up", "down", "left", "right", "up_left", "up_right", "down_left", "down_right", "zoom_in", "zoom_out")


def make_certificate(address: str = "127.0.0.1") -> tuple[bytes, bytes]:
    """Foglia autofirmata con SAN IP, CA:FALSE ed EKU serverAuth, come video_server.init_config."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "LocalCamHub LAN")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def camera(cid: str, label: str, *, ptz: bool = False, plates: bool = False, ready: bool | None = True,
           live: bool = True, lenses: int = 1, events: bool = True) -> dict[str, Any]:
    """Forma di api_v1.public_camera."""
    return {"id": cid, "label": label, "provider": "hikvision", "model": "DS-TEST", "enabled": True, "configured": True,
            "lenses": lenses,
            "capabilities": {"live": True, "continuous_recording": True, "onvif_ptz": "detect",
                             "internal_settings": True, "sd_events": True},
            "channels": [{"lens": n, "label": label + (f" - obiettivo {n}" if lenses > 1 else ""), "ready": ready}
                         for n in range(1, lenses + 1)],
            "permissions": {"snapshot": True, "events": events, "recordings": True, "plates": plates, "ptz": ptz,
                            "settings": False, "live": live}}


def sections(sdp: str) -> list[dict[str, str]]:
    result = []
    for block in re.split(r"\r?\n(?=m=)", sdp):
        match = re.match(r"m=(\w+) (\d+)", block)
        if match:
            direction = next((d for d in ("sendrecv", "sendonly", "recvonly", "inactive") if f"a={d}" in block), "sendrecv")
            result.append({"kind": match.group(1), "port": match.group(2), "direction": direction})
    return result


@dataclass
class FakeState:
    scopes: list[str] = field(default_factory=lambda: ["cameras:read", "snapshot", "live:view", "events:read", "diagnostics:read"])
    plates_enabled: bool = False
    cameras: list[dict[str, Any]] = field(default_factory=lambda: [
        camera("cancello", "Cancello", ptz=True, plates=True), camera("cortile", "Cortile")])
    server_id: str = SERVER_ID
    snapshot_limited: bool = False
    requests: list[tuple[str, str]] = field(default_factory=list)
    auth_headers: list[str | None] = field(default_factory=list)
    ptz: list[dict[str, Any]] = field(default_factory=list)
    offers: list[str] = field(default_factory=list)
    patches: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    sessions: dict[str, str] = field(default_factory=dict)
    last_event_ids: list[str | None] = field(default_factory=list)
    stream_types: list[str] = field(default_factory=list)
    events: asyncio.Queue = field(default_factory=asyncio.Queue)
    stream_open: asyncio.Event = field(default_factory=asyncio.Event)


def error(status: int, code: str, message: str = "", headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response({"error": {"status": status, "code": code, "message": message or code}}, status=status, headers=headers)


class FakeLocalCamHub:
    def __init__(self) -> None:
        self.state = FakeState()
        self.cert_pem, self.key_pem = make_certificate()
        der = x509.load_pem_x509_certificate(self.cert_pem).public_bytes(serialization.Encoding.DER)
        self.fingerprint = hashlib.sha256(der).hexdigest()
        self.runner: web.AppRunner | None = None
        self.port = 0
        self._handlers: set[asyncio.Task] = set()

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}"

    def push(self, event_type: str, data: dict[str, Any], event_id: str | None = None) -> None:
        payload = {"id": event_id, "type": event_type, "time": "2026-11-27T06:00:00+00:00", "lens": "1", **data}
        self.state.events.put_nowait((event_type, payload, event_id))

    async def start(self) -> None:
        app = web.Application(middlewares=[self._auth])
        r = app.router
        r.add_get("/api/v1/token", self._token)
        r.add_get("/api/v1/status", self._status)
        r.add_get("/api/v1/cameras", self._cameras)
        r.add_get("/api/v1/diagnostics", self._diagnostics)
        r.add_get("/api/v1/cameras/{cam}/snapshot", self._snapshot)
        r.add_get("/api/v1/cameras/{cam}/ptz", self._ptz_info)
        r.add_post("/api/v1/cameras/{cam}/ptz", self._ptz)
        r.add_post("/api/v1/cameras/{cam}/webrtc", self._offer)
        r.add_patch("/api/v1/webrtc/{session}", self._patch)
        r.add_delete("/api/v1/webrtc/{session}", self._delete)
        r.add_get("/api/v1/events/stream", self._stream)
        with tempfile.TemporaryDirectory() as tmp:
            cert, key = Path(tmp, "c.pem"), Path(tmp, "k.pem")
            cert.write_bytes(self.cert_pem)
            key.write_bytes(self.key_pem)
            context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            context.load_cert_chain(cert, key)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=context)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def close_streams(self) -> None:
        """Chiude i flussi SSE aperti (il client vedra' una disconnessione)."""
        tasks = list(self._handlers)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._handlers.clear()

    async def stop(self) -> None:
        await self.close_streams()
        if self.runner:
            await self.runner.cleanup()

    # -- middleware e permessi -------------------------------------------
    @web.middleware
    async def _auth(self, request: web.Request, handler):
        self.state.requests.append((request.method, request.path))
        header = request.headers.get("Authorization")
        self.state.auth_headers.append(header)
        if request.headers.get("Origin"):
            return error(403, "forbidden", "origin")
        if header != f"Bearer {TOKEN}":
            return error(401, "unauthorized")
        try:
            return await handler(request)
        except web.HTTPException as exc:
            return error(exc.status, exc.text or "error")

    def _need(self, scope: str) -> None:
        if scope not in self.state.scopes:
            raise _ApiError(403, "insufficient_scope")

    def _camera(self, request: web.Request, right: str | None = None) -> dict[str, Any]:
        for item in self.state.cameras:
            if item["id"] == request.match_info["cam"]:
                if right and not item["permissions"].get(right):
                    raise _ApiError(403, "forbidden")
                return item
        raise _ApiError(404, "not_found")

    # -- endpoint ------------------------------------------------------
    async def _token(self, request):
        return web.json_response({"id": "tok1", "name": "Home Assistant", "user": {"name": "Casa", "login": "casa"},
                                  "scopes": sorted(self.state.scopes), "expires": "2027-02-25T00:00:00Z",
                                  "plates_enabled": self.state.plates_enabled, "api_version": "1",
                                  "server_id": self.state.server_id})

    async def _status(self, request):
        return web.json_response({"service": "LOCALCAMHUB_V1", "api_version": "1", "server_id": self.state.server_id,
                                  "engine": "ok", "cameras": {"total": len(self.state.cameras), "ready": 1}})

    async def _cameras(self, request):
        try:
            self._need("cameras:read")
        except _ApiError as exc:
            return exc.response()
        return web.json_response({"items": self.state.cameras})

    async def _diagnostics(self, request):
        try:
            self._need("diagnostics:read")
        except _ApiError as exc:
            return exc.response()
        return web.json_response({"time": "2026-11-27T06:00:00Z", "api_version": "1", "engine": "ok",
                                  "cameras": {"visible": 2, "ready_channels": 2},
                                  "api": {"event_streams": 1, "buffered_events": 0, "webhooks": {"wh1": {"delivered": 3}}},
                                  "archive": {"configured": True, "sd_copy_enabled": True, "continuous_enabled": True,
                                              "max_gb": 100, "live_max_gb": 200,
                                              "state": {"running": False, "message": "Archivio automatico attivo", "downloaded": 0, "errors": 2},
                                              "storage": {"total_bytes": 1000 * 1024**3, "free_bytes": 750 * 1024**3},
                                              "continuous_cameras": ["cam-ip-cancello-1"], "motion_cameras": ["cam-ip-cancello-1"]}})

    async def _snapshot(self, request):
        try:
            self._need("snapshot")
            self._camera(request, "snapshot")
        except _ApiError as exc:
            return exc.response()
        if self.state.snapshot_limited:
            return error(429, "rate_limited", headers={"Retry-After": "7"})
        return web.Response(body=JPEG, content_type="image/jpeg")

    async def _ptz_info(self, request):
        try:
            self._need("ptz")
            self._camera(request, "ptz")
        except _ApiError as exc:
            return exc.response()
        return web.json_response({"pan_tilt": True, "zoom": True, "home": True, "preset_supported": True,
                                  "presets": [{"id": "1", "label": "Ingresso"}, {"id": "2", "label": "Strada"}]})

    async def _ptz(self, request):
        try:
            self._need("ptz")
            self._camera(request, "ptz")
        except _ApiError as exc:
            return exc.response()
        body = await request.json()
        if set(body) - {"action", "lens", "direction", "speed", "duration", "preset"}:
            return error(400, "invalid_request")
        if body.get("action") == "move" and (body.get("direction") not in DIRECTIONS or not 0.1 <= body.get("speed", 0.3) <= 1
                                             or not 0.1 <= body.get("duration", 0.25) <= 0.5):
            return error(400, "invalid_request")
        if body.get("action") not in ("move", "stop", "preset", "home"):
            return error(400, "invalid_request")
        self.state.ptz.append({"camera": request.match_info["cam"], **body})
        return web.json_response({"ok": True, "message": "Comando completato."})

    async def _offer(self, request):
        try:
            self._need("live:view")
            self._camera(request, "live")
        except _ApiError as exc:
            return exc.response()
        if request.content_type != "application/sdp":
            return error(400, "invalid_request")
        offer = await request.text()
        # Regole di api_v1.check_offer: solo ricezione; audio ammesso recvonly/inattivo.
        found = sections(offer)
        if any(s["kind"] in ("video", "audio") and s["port"] != "0" and s["direction"] not in ("recvonly", "inactive") for s in found):
            return error(403, "forbidden", "solo ricezione")
        if not any(s["kind"] == "video" and s["direction"] == "recvonly" for s in found):
            return error(400, "invalid_request", "serve video recvonly")
        self.state.offers.append(offer)
        sid = secrets.token_urlsafe(24)
        self.state.sessions[sid] = request.match_info["cam"]
        return web.Response(status=201, text=ANSWER, content_type="application/sdp",
                            headers={"Location": f"/api/v1/webrtc/{sid}", "Accept-Patch": "application/trickle-ice-sdpfrag"})

    async def _patch(self, request):
        if request.match_info["session"] not in self.state.sessions:
            return error(404, "not_found")
        if request.content_type != "application/trickle-ice-sdpfrag":
            return error(400, "invalid_request")
        self.state.patches.append(await request.text())
        return web.Response(status=204)

    async def _delete(self, request):
        sid = request.match_info["session"]
        if self.state.sessions.pop(sid, None) is None:
            return error(404, "not_found")
        self.state.deleted.append(sid)
        return web.Response(status=204)

    async def _stream(self, request):
        try:
            self._need("events:read")
            types = [t for t in request.query.get("types", "motion").split(",") if t]
            if "plate" in types:
                self._need("plates:read")
        except _ApiError as exc:
            return exc.response()
        self.state.stream_types.append(",".join(types))
        self.state.last_event_ids.append(request.headers.get("Last-Event-ID"))
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"})
        await response.prepare(request)
        task = asyncio.current_task()
        self._handlers.add(task)
        await response.write(b"retry: 5000\n: localcamhub v1\n\n")
        self.state.stream_open.set()
        try:
            while True:
                event_type, data, event_id = await self.state.events.get()
                if event_type not in types:
                    continue
                chunk = (f"id: {event_id}\n" if event_id else "") + f"event: {event_type}\ndata: {json.dumps(data)}\n\n"
                await response.write(chunk.encode())
        except ConnectionError:
            pass
        finally:
            self._handlers.discard(task)
        return response


class _ApiError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code

    def response(self) -> web.Response:
        return error(self.status, self.code)
