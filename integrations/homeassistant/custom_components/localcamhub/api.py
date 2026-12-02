# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Client dell'API v1 di LocalCamHub (docs/API.md, docs/openapi-v1.json). Nessuna dipendenza da HA.

TLS sempre verificato: o con il certificato del server usato come radice fidata
(controllo anche dell'indirizzo), o con l'impronta SHA-256 del certificato fissata.
Il token non parte mai su una connessione non verificata.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import re
import ssl
import time
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import aiohttp

API = "/api/v1"
FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
SESSION_PATH = re.compile(r"^/api/v1/webrtc/[A-Za-z0-9_-]{1,120}$")
MAX_JSON = 4 * 1024 * 1024
MAX_IMAGE = 16 * 1024 * 1024
MAX_SDP = 64 * 1024
MAX_EVENT = 256 * 1024
WEBHOOK_TOLERANCE = 300


class LocalCamHubError(Exception):
    """Errore generico dell'API."""

    code = ""


class CannotConnect(LocalCamHubError):
    """Server non raggiungibile (o 503 unavailable)."""


class TlsError(LocalCamHubError):
    """Certificato non corrispondente o non fidato."""


class AuthError(LocalCamHubError):
    """Token assente, errato, scaduto o revocato (401)."""


class Forbidden(LocalCamHubError):
    """Token valido ma senza lo scope (insufficient_scope) o il permesso sulla camera (403)."""


class NotFound(LocalCamHubError):
    """Risorsa inesistente o camera non visibile al token (404)."""


class RateLimited(LocalCamHubError):
    """429 rate_limited / camera_busy: rispettare retry_after."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def normalize_fingerprint(value: str) -> str:
    """Accetta 'AA:BB:..', 'aa bb ..' o 64 cifre esadecimali; restituisce minuscolo senza separatori."""
    text = re.sub(r"[\s:-]", "", (value or "")).lower()
    if text.startswith("sha256"):
        text = text[6:].lstrip("=")
    if not FINGERPRINT.fullmatch(text):
        raise ValueError("invalid_fingerprint")
    return text


def format_fingerprint(value: str) -> str:
    text = normalize_fingerprint(value).upper()
    return ":".join(text[i:i + 2] for i in range(0, 64, 2))


def normalize_url(value: str) -> str:
    """Solo https, solo origine (niente percorso, query, credenziali)."""
    parts = urlsplit((value or "").strip())
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("invalid_url")
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError("invalid_url")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("invalid_url") from None
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port and port != 443 else "")


def ssl_context_for_certificate(pem: str) -> ssl.SSLContext:
    """Il certificato del server (autofirmato) diventa l'unica radice fidata."""
    try:
        context = ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError, TypeError):
        raise ValueError("invalid_certificate") from None
    # Il certificato di LocalCamHub e' una foglia autofirmata: la modalita'
    # rigorosa di OpenSSL pretende estensioni da CA che una foglia non ha.
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def certificate_fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


async def fetch_server_certificate(url: str, timeout: float = 10) -> tuple[str, str]:
    """Legge il certificato presentato SENZA fidarsene e senza inviare dati.

    Serve solo a mostrarne l'impronta all'utente, che deve confrontarla con quella
    letta sul server prima di confermare. Restituisce (impronta, PEM).
    """
    parts = urlsplit(normalize_url(url))
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    probe.check_hostname = False
    probe.verify_mode = ssl.CERT_NONE  # lettura dell'impronta, nessun dato applicativo
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(parts.hostname, parts.port or 443, ssl=probe, server_hostname=parts.hostname),
            timeout,
        )
    except (OSError, asyncio.TimeoutError, ssl.SSLError) as exc:
        raise CannotConnect(str(exc)) from None
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, ssl.SSLError):
            pass
    if not der:
        raise TlsError("no_certificate")
    return certificate_fingerprint(der), ssl.DER_cert_to_PEM_cert(der)


def webhook_signature(secret: str, timestamp: str, body: bytes) -> str:
    """Firma dei webhook di LocalCamHub: v1=<HMAC-SHA256(segreto, timestamp + '.' + corpo)>."""
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return "v1=" + mac.hexdigest()


def verify_webhook(secret: str, timestamp: str | None, body: bytes, signature: str | None,
                   now: float | None = None, tolerance: int = WEBHOOK_TOLERANCE) -> bool:
    """Firma HMAC-SHA256 su 'timestamp.body', con finestra contro le ripetizioni."""
    if not secret or not timestamp or not signature or not re.fullmatch(r"\d{1,12}", timestamp):
        return False
    if abs((time.time() if now is None else now) - int(timestamp)) > tolerance:
        return False
    return hmac.compare_digest(webhook_signature(secret, timestamp, body), signature.strip())


@dataclass
class Channel:
    lens: int
    label: str
    ready: bool | None


@dataclass
class Camera:
    """Telecamera come la descrive GET /api/v1/cameras (solo quelle visibili al token)."""

    id: str
    name: str
    provider: str = ""
    model: str = ""
    enabled: bool = True
    configured: bool = True
    channels: list[Channel] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)
    permissions: dict[str, bool] = field(default_factory=dict)
    ptz_info: dict[str, Any] | None = None

    @classmethod
    def parse(cls, item: dict[str, Any]) -> Camera:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise LocalCamHubError("invalid_camera")
        caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        perms = item.get("permissions") if isinstance(item.get("permissions"), dict) else {}
        label = str(item.get("label") or item.get("name") or item["id"])[:100]
        channels = []
        for raw in item.get("channels") or []:
            if isinstance(raw, dict) and type(raw.get("lens")) is int and 1 <= raw["lens"] <= 4:
                ready = raw.get("ready")
                channels.append(Channel(raw["lens"], str(raw.get("label") or label)[:100],
                                        ready if isinstance(ready, bool) else None))
        if not channels:
            lenses = item.get("lenses") if type(item.get("lenses")) is int else 1
            channels = [Channel(n, label, None) for n in range(1, max(1, min(4, lenses)) + 1)]
        return cls(
            id=item["id"][:120], name=label,
            provider=str(item.get("provider") or "")[:40], model=str(item.get("model") or "")[:80],
            enabled=item.get("enabled", True) is not False, configured=item.get("configured", True) is not False,
            channels=channels, capabilities=caps, permissions={k: bool(v) for k, v in perms.items()},
        )

    def can(self, right: str) -> bool:
        return bool(self.permissions.get(right))

    def channel(self, lens: int) -> Channel | None:
        return next((c for c in self.channels if c.lens == lens), None)

    def online(self, lens: int | None = None) -> bool:
        if not self.enabled or not self.configured:
            return False
        channels = [self.channel(lens)] if lens else self.channels
        return any(c is not None and c.ready is True for c in channels)

    @property
    def presets(self) -> list[dict[str, str]]:
        values = (self.ptz_info or {}).get("presets") or []
        return [p for p in values if isinstance(p, dict) and isinstance(p.get("id"), str)]


@dataclass
class Event:
    id: str | None
    type: str
    data: dict[str, Any]


def parse_event(event_type: str | None, data: str, event_id: str | None = None) -> Event | None:
    """Evento SSE (data = evento) o consegna webhook ({id, webhook, type, created, event:{...}})."""
    try:
        payload = json.loads(data) if data else {}
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("event"), dict) and "webhook" in payload:
        payload = payload["event"]
    kind = payload.get("type") or event_type
    if not isinstance(kind, str) or not kind:
        return None
    ident = payload.get("id")
    return Event(str(ident) if ident is not None else event_id, kind, payload)


class LocalCamHubClient:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str, *,
                 fingerprint: str | None = None, ca_pem: str | None = None) -> None:
        if bool(fingerprint) == bool(ca_pem):
            raise ValueError("tls_required")  # esattamente uno dei due: mai TLS non verificato
        self.base = normalize_url(url)
        self._session = session
        self._token = token
        self._ssl: ssl.SSLContext | aiohttp.Fingerprint = (
            aiohttp.Fingerprint(bytes.fromhex(normalize_fingerprint(fingerprint))) if fingerprint
            else ssl_context_for_certificate(ca_pem or "")
        )

    # -- trasporto -------------------------------------------------------
    def _url(self, path: str) -> str:
        return self.base + API + path

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        headers.update(extra or {})
        return headers

    def _session_url(self, location: str) -> str:
        """Location della sessione WHEP: solo stesso server e percorso atteso (niente token altrove)."""
        target = urljoin(self.base + "/", location)
        parts, base = urlsplit(target), urlsplit(self.base)
        if (parts.scheme, parts.netloc) != (base.scheme, base.netloc) or not SESSION_PATH.fullmatch(parts.path) or parts.query:
            raise LocalCamHubError("invalid_session_location")
        return target

    @staticmethod
    def _raise_for(status: int, body: bytes, headers: Any = None) -> None:
        if status < 400:
            return
        code, message = "", body.decode("utf-8", "replace")[:300]
        try:
            error = json.loads(body).get("error")
            if isinstance(error, dict):
                code, message = str(error.get("code") or ""), str(error.get("message") or "")[:300]
        except (ValueError, AttributeError):
            pass
        text = f"{code}: {message}" if code else message or f"HTTP {status}"
        if status == 401:
            exc: LocalCamHubError = AuthError(text)
        elif status == 403:
            exc = Forbidden(text)
        elif status == 404:
            exc = NotFound(text)
        elif status == 429:
            try:
                retry = float((headers or {}).get("Retry-After", "30"))
            except ValueError:
                retry = 30.0
            exc = RateLimited(text, max(1.0, min(retry, 600.0)))
        elif status == 503:
            exc = CannotConnect(text)
        else:
            exc = LocalCamHubError(f"HTTP {status} {text}")
        exc.code = code
        raise exc

    async def _request(self, method: str, url: str, *, limit: int = MAX_JSON, headers: dict[str, str] | None = None,
                       timeout: float = 15, **kwargs: Any) -> tuple[int, dict[str, str], bytes]:
        try:
            async with self._session.request(
                method, url, headers=self._headers(headers), ssl=self._ssl, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout), **kwargs,
            ) as response:
                body = await response.content.read(limit + 1)
                if len(body) > limit:
                    raise LocalCamHubError("response_too_large")
                if 300 <= response.status < 400:
                    raise LocalCamHubError("unexpected_redirect")
                self._raise_for(response.status, body, response.headers)
                return response.status, dict(response.headers), body
        except (aiohttp.ServerFingerprintMismatch, aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError) as exc:
            raise TlsError(str(exc)) from None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise CannotConnect(str(exc) or type(exc).__name__) from None

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        _, _, body = await self._request(method, self._url(path), **kwargs)
        try:
            return json.loads(body) if body else {}
        except ValueError:
            raise LocalCamHubError("invalid_json") from None

    @staticmethod
    def _camera_path(camera_id: str, tail: str = "") -> str:
        return f"/cameras/{quote(camera_id, safe='')}{tail}"

    # -- API -------------------------------------------------------------
    async def token(self) -> dict[str, Any]:
        """GET /token: {id, name, user, scopes, expires, plates_enabled, api_version, server_id}."""
        data = await self._json("GET", "/token")
        if (not isinstance(data, dict) or not isinstance(data.get("scopes"), list)
                or not isinstance(data.get("server_id"), str) or not data["server_id"]):
            raise LocalCamHubError("invalid_token_info")
        return data

    async def status(self) -> dict[str, Any]:
        data = await self._json("GET", "/status")
        return data if isinstance(data, dict) else {}

    async def cameras(self) -> list[Camera]:
        data = await self._json("GET", "/cameras")
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise LocalCamHubError("invalid_cameras")
        return [Camera.parse(item) for item in items]

    async def diagnostics(self) -> dict[str, Any]:
        data = await self._json("GET", "/diagnostics")
        return data if isinstance(data, dict) else {}

    async def snapshot(self, camera_id: str, lens: int = 1) -> bytes:
        _, headers, body = await self._request(
            "GET", self._url(self._camera_path(camera_id, "/snapshot")), limit=MAX_IMAGE,
            headers={"Accept": "image/jpeg"}, params={"lens": str(int(lens))}, timeout=20,
        )
        if not headers.get("Content-Type", "").startswith("image/"):
            raise LocalCamHubError("invalid_snapshot")
        return body

    async def ptz_info(self, camera_id: str, lens: int = 1) -> dict[str, Any]:
        """{pan_tilt, zoom, presets:[{id, label}], home, preset_supported} (interroga la camera)."""
        data = await self._json("GET", self._camera_path(camera_id, "/ptz"), params={"lens": str(int(lens))}, timeout=110)
        return data if isinstance(data, dict) else {}

    async def ptz(self, camera_id: str, command: dict[str, Any]) -> None:
        await self._request("POST", self._url(self._camera_path(camera_id, "/ptz")), json=command, timeout=70)

    async def webrtc_offer(self, camera_id: str, offer_sdp: str, lens: int = 1) -> tuple[str, str]:
        """WHEP: offerta SDP completa -> (risposta SDP con candidati, URL della sessione)."""
        status, headers, body = await self._request(
            "POST", self._url(self._camera_path(camera_id, "/webrtc")), limit=MAX_SDP, params={"lens": str(int(lens))},
            headers={"Content-Type": "application/sdp", "Accept": "application/sdp"}, data=offer_sdp.encode(), timeout=30,
        )
        if status != 201 or "Location" not in headers:
            raise LocalCamHubError("invalid_whep_answer")
        return body.decode("utf-8"), self._session_url(headers["Location"])

    async def webrtc_candidate(self, session_url: str, fragment: str) -> bool:
        """Trickle ICE (PATCH WHEP). False se rifiutato: il collegamento resta valido."""
        try:
            await self._request("PATCH", self._session_url(session_url), limit=MAX_SDP,
                                headers={"Content-Type": "application/trickle-ice-sdpfrag"}, data=fragment.encode())
        except LocalCamHubError as exc:
            if isinstance(exc, (AuthError, TlsError)):
                raise
            return False
        return True

    async def webrtc_close(self, session_url: str) -> None:
        try:
            await self._request("DELETE", self._session_url(session_url), limit=MAX_SDP, timeout=10)
        except NotFound:
            pass

    async def events(self, last_event_id: str | None = None, on_open: Callable[[], None] | None = None,
                     types: tuple[str, ...] = ("motion",)) -> AsyncIterator[Event]:
        """Flusso SSE degli eventi. Termina quando il server chiude; gli errori si propagano."""
        headers = self._headers({"Accept": "text/event-stream", "Cache-Control": "no-cache"})
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        try:
            async with self._session.get(
                self._url("/events/stream"), headers=headers, ssl=self._ssl, allow_redirects=False,
                params={"types": ",".join(types)},
                timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=60),
            ) as response:
                if response.status != 200:
                    self._raise_for(response.status, await response.content.read(4096), response.headers)
                    raise LocalCamHubError(f"HTTP {response.status}")
                if not response.headers.get("Content-Type", "").startswith("text/event-stream"):
                    raise LocalCamHubError("invalid_event_stream")
                if on_open:
                    on_open()
                event_type: str | None = None
                event_id: str | None = None
                data: list[str] = []
                size = 0
                async for raw in response.content:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if not line:
                        if data:
                            event = parse_event(event_type, "\n".join(data), event_id)
                            if event:
                                yield event
                        event_type, data, size = None, [], 0
                        continue
                    if line.startswith(":"):
                        continue  # keepalive
                    name, _, value = line.partition(":")
                    value = value[1:] if value.startswith(" ") else value
                    size += len(value)
                    if size > MAX_EVENT:
                        raise LocalCamHubError("event_too_large")
                    if name == "event":
                        event_type = value
                    elif name == "data":
                        data.append(value)
                    elif name == "id" and "\0" not in value:
                        event_id = value
        except (aiohttp.ServerFingerprintMismatch, aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError) as exc:
            raise TlsError(str(exc)) from None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise CannotConnect(str(exc) or type(exc).__name__) from None
