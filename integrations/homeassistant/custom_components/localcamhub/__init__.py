# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Integrazione LocalCamHub per Home Assistant: solo LAN, API v1 con token."""
from __future__ import annotations

from dataclasses import dataclass
import logging

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AuthError, LocalCamHubClient, LocalCamHubError, TlsError, parse_event, verify_webhook
from .const import (
    CONF_CA_PEM, CONF_FINGERPRINT, CONF_PUSH, CONF_SERVER_ID, CONF_TOKEN, CONF_URL, CONF_WEBHOOK_ID,
    CONF_WEBHOOK_SECRET, DOMAIN, PLATFORMS, PUSH_SSE, PUSH_WEBHOOK, SCOPE_CAMERAS, SCOPE_EVENTS,
)
from .coordinator import LocalCamHubCoordinator, run_event_stream
from .entity import server_device

_LOGGER = logging.getLogger(__name__)
MAX_WEBHOOK_BODY = 256 * 1024


@dataclass
class LocalCamHubData:
    client: LocalCamHubClient
    coordinator: LocalCamHubCoordinator


type LocalCamHubConfigEntry = ConfigEntry[LocalCamHubData]


def build_client(hass: HomeAssistant, data: dict) -> LocalCamHubClient:
    return LocalCamHubClient(
        async_get_clientsession(hass), data[CONF_URL], data[CONF_TOKEN],
        fingerprint=data.get(CONF_FINGERPRINT) or None, ca_pem=data.get(CONF_CA_PEM) or None,
    )


async def async_setup_entry(hass: HomeAssistant, entry: LocalCamHubConfigEntry) -> bool:
    client = build_client(hass, dict(entry.data))
    tls_issue, identity_issue = f"tls_mismatch_{entry.entry_id}", f"server_changed_{entry.entry_id}"
    try:
        token = await client.token()
    except AuthError as exc:
        raise ConfigEntryAuthFailed(str(exc)) from exc
    except TlsError as exc:
        # Certificato rinnovato o server diverso: non si prosegue e non si ripiega su TLS non verificato.
        ir.async_create_issue(hass, DOMAIN, tls_issue, is_fixable=False, severity=ir.IssueSeverity.ERROR,
                              translation_key="tls_mismatch", translation_placeholders={"url": client.base})
        raise ConfigEntryNotReady(f"Certificato non corrispondente: {exc}") from exc
    except LocalCamHubError as exc:
        raise ConfigEntryNotReady(str(exc)) from exc
    ir.async_delete_issue(hass, DOMAIN, tls_issue)
    expected = entry.data.get(CONF_SERVER_ID) or entry.unique_id
    if token["server_id"] != expected:
        # Stesso certificato fissato ma identita' diversa: si chiede di riconfigurare.
        ir.async_create_issue(hass, DOMAIN, identity_issue, is_fixable=False, severity=ir.IssueSeverity.ERROR,
                              translation_key="server_changed", translation_placeholders={"url": client.base})
        raise ConfigEntryNotReady("Il gateway risponde con un identificativo diverso da quello configurato.")
    ir.async_delete_issue(hass, DOMAIN, identity_issue)
    if SCOPE_CAMERAS not in token.get("scopes", []):
        raise ConfigEntryAuthFailed("Il token non ha lo scope cameras:read")

    coordinator = LocalCamHubCoordinator(hass, entry, client, token)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = LocalCamHubData(client, coordinator)
    # Il gateway e' registrato per primo: le camere vi si agganciano con via_device_id.
    dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **server_device(coordinator))

    push = entry.options.get(CONF_PUSH, PUSH_SSE)
    if SCOPE_EVENTS in coordinator.scopes and push == PUSH_SSE:
        entry.async_create_background_task(hass, run_event_stream(hass, entry, coordinator), f"{DOMAIN}_events")
    elif SCOPE_EVENTS in coordinator.scopes and push == PUSH_WEBHOOK and entry.options.get(CONF_WEBHOOK_ID):
        _register_webhook(hass, entry, coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(hass, coordinator.async_load_ptz(), f"{DOMAIN}_ptz_info")
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    entry.async_on_unload(coordinator.shutdown_push)
    return True


def _register_webhook(hass: HomeAssistant, entry: ConfigEntry, coordinator: LocalCamHubCoordinator) -> None:
    webhook_id = entry.options[CONF_WEBHOOK_ID]
    secret = entry.options.get(CONF_WEBHOOK_SECRET, "")

    async def handle(hass: HomeAssistant, _webhook_id: str, request: web.Request) -> web.Response:
        body = await request.content.read(MAX_WEBHOOK_BODY + 1)
        if len(body) > MAX_WEBHOOK_BODY:
            return web.Response(status=413)
        if not verify_webhook(secret, request.headers.get("X-LocalCamHub-Timestamp"), body,
                              request.headers.get("X-LocalCamHub-Signature")):
            _LOGGER.warning("Webhook LocalCamHub con firma non valida da %s", request.remote)
            return web.Response(status=401)
        event = parse_event(request.headers.get("X-LocalCamHub-Event"), body.decode("utf-8", "replace"),
                            request.headers.get("X-LocalCamHub-Delivery"))
        if event is None:
            return web.Response(status=400)
        coordinator.handle_event(event)
        return web.Response(status=204)

    # local_only: il webhook non e' raggiungibile da Home Assistant Cloud / remote UI.
    webhook.async_register(hass, DOMAIN, "LocalCamHub", webhook_id, handle, local_only=True, allowed_methods=["POST"])
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))
    # Con i webhook non c'e' una connessione da sorvegliare: stato iniziale "nessun movimento".
    coordinator.set_push_connected(True)


async def _options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LocalCamHubConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    for prefix in ("tls_mismatch", "server_changed"):
        ir.async_delete_issue(hass, DOMAIN, f"{prefix}_{entry.entry_id}")
