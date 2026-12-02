# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Config flow: TLS mai disattivato, impronta confrontata, reauth, riconfigura, opzioni webhook."""
from __future__ import annotations

from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType

from custom_components.localcamhub.const import (
    CONF_CA_PEM, CONF_FINGERPRINT, CONF_PLATES, CONF_PUSH, CONF_SERVER_ID, CONF_TLS_MODE, CONF_TOKEN, CONF_URL,
    CONF_WEBHOOK_ID, CONF_WEBHOOK_SECRET, DOMAIN,
)

from .conftest import setup
from .fake_server import SERVER_ID, TOKEN


async def start(hass, fake, mode="fingerprint", token=TOKEN):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: fake.url + "/", CONF_TOKEN: token, CONF_TLS_MODE: mode})


async def test_fingerprint_flow(hass, fake):
    result = await start(hass, fake)
    assert result["step_id"] == "fingerprint"
    # L'impronta presentata in rete e' mostrata, ma va confermata con quella letta sul server.
    assert result["description_placeholders"]["presented"].replace(":", "").lower() == fake.fingerprint
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: "11" * 32})
    assert result["errors"] == {CONF_FINGERPRINT: "fingerprint_mismatch"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: "zz"})
    assert result["errors"] == {CONF_FINGERPRINT: "invalid_fingerprint"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: fake.fingerprint.upper()})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "LocalCamHub (127.0.0.1)"
    assert result["data"] == {CONF_URL: fake.url, CONF_TOKEN: TOKEN, CONF_FINGERPRINT: fake.fingerprint, CONF_SERVER_ID: SERVER_ID}
    assert result["result"].unique_id == SERVER_ID
    await hass.async_block_till_done()


async def test_certificate_flow_rejects_private_key(hass, fake):
    result = await start(hass, fake, mode="certificate")
    assert result["step_id"] == "certificate"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CA_PEM: fake.key_pem.decode()})
    assert result["errors"] == {CONF_CA_PEM: "invalid_certificate"}
    garbled = "-----BEGIN CERTIFICATE-----\nnon-base64\n-----END CERTIFICATE-----\n"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CA_PEM: garbled})
    assert result["errors"] == {"base": "invalid_certificate"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_CA_PEM: fake.cert_pem.decode()})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_FINGERPRINT not in result["data"] and "BEGIN CERTIFICATE" in result["data"][CONF_CA_PEM]
    await hass.async_block_till_done()


async def test_bad_token_and_missing_scope(hass, fake):
    result = await start(hass, fake, token="sbagliato")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: fake.fingerprint})
    assert result["errors"] == {"base": "invalid_auth"}
    fake.state.scopes = ["events:read"]
    result = await start(hass, fake)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: fake.fingerprint})
    assert result["errors"] == {"base": "missing_scope"}


async def test_http_url_refused(hass, fake):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_URL: f"http://127.0.0.1:{fake.port}", CONF_TOKEN: TOKEN, CONF_TLS_MODE: "fingerprint"})
    assert result["errors"] == {CONF_URL: "invalid_url"}


async def test_already_configured(hass, fake, entry_factory):
    entry_factory()
    result = await start(hass, fake)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: fake.fingerprint})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reauth(hass, fake, entry_factory):
    entry = entry_factory(token="vecchio")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows and flows[0]["context"]["source"] == "reauth"
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {CONF_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == TOKEN
    await hass.async_block_till_done()


async def test_reconfigure_after_certificate_regeneration(hass, fake, entry_factory):
    """Certificato rigenerato: nuova impronta e nuovo server_id; la chiave delle entita' resta."""
    entry = entry_factory()
    fake.state.server_id = "f" * 32
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: fake.url, CONF_TLS_MODE: "fingerprint"})
    assert result["step_id"] == "fingerprint"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_FINGERPRINT: fake.fingerprint})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_SERVER_ID] == "f" * 32 and entry.unique_id == SERVER_ID
    await hass.async_block_till_done()


async def test_options_webhook(hass, fake, entry_factory):
    entry = entry_factory()
    await setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    # Senza plates:read (e targhe abilitate sull'utente) l'opzione targhe non viene proposta.
    assert CONF_PLATES not in {str(key) for key in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_PUSH: "webhook", "motion_off_delay": 20})
    assert result["step_id"] == "webhook" and "/api/webhook/" in result["description_placeholders"]["webhook_url"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_WEBHOOK_SECRET: "non-valido"})
    assert result["errors"] == {CONF_WEBHOOK_SECRET: "invalid_webhook_secret"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_WEBHOOK_SECRET: "whsec_" + "a" * 32})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_PUSH] == "webhook" and entry.options[CONF_WEBHOOK_ID]
    assert entry.options[CONF_WEBHOOK_SECRET] == "whsec_" + "a" * 32


async def test_plates_option_offered_only_when_possible(hass, fake, entry_factory):
    fake.state.scopes.append("plates:read")
    fake.state.plates_enabled = True
    entry = entry_factory()
    await setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_PLATES in {str(key) for key in result["data_schema"].schema}
