# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Configurazione: URL https, token API v1 e certificato fissato (PEM o impronta SHA-256).

Non esiste un'opzione per disattivare la verifica TLS.
"""
from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector, NumberSelector, NumberSelectorConfig, NumberSelectorMode, SelectSelector,
    SelectSelectorConfig, SelectSelectorMode, TextSelector, TextSelectorConfig, TextSelectorType,
)

from . import build_client
from .api import (
    AuthError, CannotConnect, Forbidden, LocalCamHubError, TlsError, fetch_server_certificate, format_fingerprint,
    normalize_fingerprint, normalize_url,
)
from .const import (
    CONF_CA_PEM, CONF_FINGERPRINT, CONF_MOTION_OFF_DELAY, CONF_SERVER_ID, CONF_PLATES, CONF_PUSH, CONF_TLS_MODE, CONF_TOKEN, CONF_URL,
    CONF_WEBHOOK_ID, CONF_WEBHOOK_SECRET, DEFAULT_MOTION_OFF_DELAY, DOMAIN, PUSH_POLLING, PUSH_SSE, PUSH_WEBHOOK,
    SCOPE_CAMERAS, SCOPE_PLATES, TLS_CERTIFICATE, TLS_FINGERPRINT,
)

_LOGGER = logging.getLogger(__name__)
PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
MULTILINE = TextSelector(TextSelectorConfig(multiline=True))


async def validate(hass, data: dict[str, Any]) -> dict[str, Any]:
    """GET /api/v1/token con il certificato fissato; restituisce le informazioni del token."""
    client = build_client(hass, data)
    token = await client.token()
    if SCOPE_CAMERAS not in token.get("scopes", []):
        raise Forbidden("missing_scope")
    return token


def error_key(exc: Exception) -> str:
    if isinstance(exc, TlsError):
        return "tls_mismatch"
    if isinstance(exc, AuthError):
        return "invalid_auth"
    if isinstance(exc, Forbidden):
        return "missing_scope"
    if isinstance(exc, CannotConnect):
        return "cannot_connect"
    if isinstance(exc, ValueError):
        return str(exc) if str(exc) in ("invalid_url", "invalid_fingerprint") else "invalid_certificate"
    return "unknown"


class LocalCamHubConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._presented: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LocalCamHubOptionsFlow()

    # -- passo 1: indirizzo, token, tipo di verifica ------------------------
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self._data = {CONF_URL: normalize_url(user_input[CONF_URL]), CONF_TOKEN: user_input[CONF_TOKEN].strip()}
            except ValueError as exc:
                errors[CONF_URL] = error_key(exc)
            else:
                if user_input[CONF_TLS_MODE] == TLS_CERTIFICATE:
                    return await self.async_step_certificate()
                return await self.async_step_fingerprint()
        return self.async_show_form(step_id="user", errors=errors, data_schema=vol.Schema({
            vol.Required(CONF_URL, default=(user_input or {}).get(CONF_URL, "https://")): str,
            vol.Required(CONF_TOKEN): PASSWORD,
            vol.Required(CONF_TLS_MODE, default=TLS_FINGERPRINT): SelectSelector(SelectSelectorConfig(
                options=[TLS_FINGERPRINT, TLS_CERTIFICATE], mode=SelectSelectorMode.LIST, translation_key="tls_mode")),
        }))

    # -- passo 2a: impronta SHA-256 confrontata con quella letta sul server --
    async def async_step_fingerprint(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if self._presented is None:
            try:
                self._presented, _ = await fetch_server_certificate(self._data[CONF_URL])
            except LocalCamHubError:
                self._presented = ""
        if user_input is not None:
            try:
                typed = normalize_fingerprint(user_input[CONF_FINGERPRINT])
            except ValueError:
                errors[CONF_FINGERPRINT] = "invalid_fingerprint"
            else:
                if self._presented and typed != self._presented:
                    # Quello che l'utente ha letto sul server non e' cio' che risponde in rete.
                    errors[CONF_FINGERPRINT] = "fingerprint_mismatch"
                else:
                    return await self._finish({**self._data, CONF_FINGERPRINT: typed}, errors, "fingerprint")
        return self.async_show_form(
            step_id="fingerprint", errors=errors,
            data_schema=vol.Schema({vol.Required(CONF_FINGERPRINT): str}),
            description_placeholders={
                "url": self._data[CONF_URL],
                "presented": format_fingerprint(self._presented) if self._presented else "-",
            },
        )

    # -- passo 2b: certificato PEM del server usato come unica radice ---------
    async def async_step_certificate(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            pem = user_input[CONF_CA_PEM].strip()
            if "-----BEGIN CERTIFICATE-----" not in pem or "PRIVATE KEY" in pem:
                errors[CONF_CA_PEM] = "invalid_certificate"
            else:
                return await self._finish({**self._data, CONF_CA_PEM: pem + "\n"}, errors, "certificate")
        return self.async_show_form(step_id="certificate", errors=errors,
                                    data_schema=vol.Schema({vol.Required(CONF_CA_PEM): MULTILINE}),
                                    description_placeholders={"url": self._data[CONF_URL]})

    async def _finish(self, data: dict[str, Any], errors: dict[str, str], step: str) -> ConfigFlowResult:
        try:
            token = await validate(self.hass, data)
        except (LocalCamHubError, ValueError) as exc:
            errors["base"] = error_key(exc)
        except Exception:  # noqa: BLE001 - mostrato come errore generico
            _LOGGER.exception("Errore inatteso durante la verifica di LocalCamHub")
            errors["base"] = "unknown"
        else:
            data = {**data, CONF_SERVER_ID: token["server_id"]}
            if self.source == "reconfigure":
                # Il server_id del gateway deriva dal certificato: dopo una rigenerazione cambia.
                # L'impronta nuova e' appena stata verificata dall'utente; la chiave delle entita'
                # (unique_id della voce) resta quella originale.
                return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data=data)
            await self.async_set_unique_id(token["server_id"])
            self._abort_if_unique_id_configured()
            host = urlsplit(data[CONF_URL]).hostname or "LAN"
            return self.async_create_entry(title=f"LocalCamHub ({host})", data=data)
        if step == "fingerprint":
            return self.async_show_form(
                step_id="fingerprint", errors=errors, data_schema=vol.Schema({vol.Required(CONF_FINGERPRINT): str}),
                description_placeholders={"url": data[CONF_URL],
                                          "presented": format_fingerprint(self._presented) if self._presented else "-"})
        return self.async_show_form(step_id="certificate", errors=errors,
                                    data_schema=vol.Schema({vol.Required(CONF_CA_PEM): MULTILINE}),
                                    description_placeholders={"url": data[CONF_URL]})

    # -- certificato rinnovato o server spostato -----------------------------
    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if user_input is None:
            return self.async_show_form(step_id="reconfigure", data_schema=vol.Schema({
                vol.Required(CONF_URL, default=entry.data[CONF_URL]): str,
                vol.Required(CONF_TLS_MODE, default=TLS_CERTIFICATE if entry.data.get(CONF_CA_PEM) else TLS_FINGERPRINT):
                    SelectSelector(SelectSelectorConfig(options=[TLS_FINGERPRINT, TLS_CERTIFICATE],
                                                        mode=SelectSelectorMode.LIST, translation_key="tls_mode")),
            }))
        try:
            self._data = {CONF_URL: normalize_url(user_input[CONF_URL]), CONF_TOKEN: entry.data[CONF_TOKEN]}
        except ValueError:
            return self.async_show_form(step_id="reconfigure", errors={CONF_URL: "invalid_url"}, data_schema=vol.Schema({
                vol.Required(CONF_URL, default=entry.data[CONF_URL]): str,
                vol.Required(CONF_TLS_MODE, default=TLS_FINGERPRINT): SelectSelector(SelectSelectorConfig(
                    options=[TLS_FINGERPRINT, TLS_CERTIFICATE], mode=SelectSelectorMode.LIST, translation_key="tls_mode")),
            }))
        if user_input[CONF_TLS_MODE] == TLS_CERTIFICATE:
            return await self.async_step_certificate()
        return await self.async_step_fingerprint()

    # -- token revocato o scaduto --------------------------------------------
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_TOKEN: user_input[CONF_TOKEN].strip()}
            try:
                token = await validate(self.hass, data)
            except (LocalCamHubError, ValueError) as exc:
                errors["base"] = error_key(exc)
            else:
                if token["server_id"] != (entry.data.get(CONF_SERVER_ID) or entry.unique_id):
                    return self.async_abort(reason="wrong_server")
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(step_id="reauth_confirm", errors=errors,
                                    data_schema=vol.Schema({vol.Required(CONF_TOKEN): PASSWORD}),
                                    description_placeholders={"url": entry.data[CONF_URL]})


class LocalCamHubOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        options = self.config_entry.options
        runtime = getattr(self.config_entry, "runtime_data", None)
        # L'opzione targhe compare solo se il token le consente (scope e targhe abilitate sull'utente).
        plates_possible = runtime is None or (
            SCOPE_PLATES in runtime.coordinator.scopes and bool(runtime.coordinator.token.get("plates_enabled")))
        if user_input is not None:
            self._options = {**options, **user_input}
            if user_input[CONF_PUSH] == PUSH_WEBHOOK:
                self._options.setdefault(CONF_WEBHOOK_ID, webhook.async_generate_id())
                return await self.async_step_webhook()
            return self.async_create_entry(data=self._options)
        schema: dict[Any, Any] = {
            vol.Required(CONF_PUSH, default=options.get(CONF_PUSH, PUSH_SSE)): SelectSelector(SelectSelectorConfig(
                options=[PUSH_SSE, PUSH_WEBHOOK, PUSH_POLLING], mode=SelectSelectorMode.LIST, translation_key="push")),
            vol.Required(CONF_MOTION_OFF_DELAY, default=options.get(CONF_MOTION_OFF_DELAY, DEFAULT_MOTION_OFF_DELAY)):
                NumberSelector(NumberSelectorConfig(min=5, max=600, step=1, mode=NumberSelectorMode.BOX,
                                                    unit_of_measurement="s")),
        }
        if plates_possible:
            schema[vol.Required(CONF_PLATES, default=options.get(CONF_PLATES, False))] = BooleanSelector()
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

    async def async_step_webhook(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Il webhook si crea sul gateway con questo URL; il segreto whsec_ lo mostra il gateway."""
        errors: dict[str, str] = {}
        if user_input is not None:
            secret = user_input[CONF_WEBHOOK_SECRET].strip()
            if not re.fullmatch(r"whsec_[A-Za-z0-9_-]{16,200}", secret):
                errors[CONF_WEBHOOK_SECRET] = "invalid_webhook_secret"
            else:
                return self.async_create_entry(data={**self._options, CONF_WEBHOOK_SECRET: secret})
        url = webhook.async_generate_url(self.hass, self._options[CONF_WEBHOOK_ID], allow_internal=True,
                                         allow_external=False, prefer_external=False)
        return self.async_show_form(step_id="webhook", errors=errors,
                                    data_schema=vol.Schema({vol.Required(CONF_WEBHOOK_SECRET): PASSWORD}),
                                    description_placeholders={"webhook_url": url})
