# Copyright (C) 2026 LocalCamHub contributors; SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.localcamhub.const import CONF_FINGERPRINT, CONF_SERVER_ID, CONF_TOKEN, CONF_URL, DOMAIN

from .fake_server import TOKEN, FakeLocalCamHub


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
async def fake(socket_enabled):
    server = FakeLocalCamHub()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture
def entry_factory(hass, fake):
    def make(options: dict | None = None, **data) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN, unique_id=fake.state.server_id, title="LocalCamHub (127.0.0.1)",
            data={CONF_URL: fake.url, CONF_TOKEN: TOKEN, CONF_FINGERPRINT: fake.fingerprint,
                  CONF_SERVER_ID: fake.state.server_id, **data},
            options=options or {},
        )
        entry.add_to_hass(hass)
        return entry
    return make


async def setup(hass, entry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
