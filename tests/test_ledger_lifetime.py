"""A pause outlives a reload of BlueSight and ends when BlueSight is disabled.

Driven through Home Assistant's own entry lifecycle on a BlueSight entry that
is really set up, so the hooks are proven called and not only callable. Needs
the ``hass`` fixture, so it runs on CI/Linux only (see ``test_config_flow``).
"""
from __future__ import annotations

from unittest.mock import AsyncMock, call, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component.plugins")

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bluesight import _shared_ledger
from custom_components.bluesight.const import DATA_LEDGER, DOMAIN
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant

ADDR = "AA:BB:CC:DD:EE:01"


@pytest.fixture(autouse=True)
def _auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def expected_lingering_timers() -> bool:
    """Home Assistant's own Bluetooth scanner watchdog; see test_config_flow."""
    return True


@pytest.fixture
async def bluesight(hass: HomeAssistant):
    """A loaded BlueSight entry, and an integration it has paused."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    paused = MockConfigEntry(domain="fake_owner", title="Madoka")
    paused.add_to_hass(hass)
    _shared_ledger(hass).pause(paused.entry_id, [ADDR])
    return entry, paused


async def test_disabling_bluesight_resumes_every_paused_integration(
    hass: HomeAssistant, bluesight
) -> None:
    entry, paused = bluesight
    real_setup = hass.config_entries.async_setup
    setup = AsyncMock(side_effect=real_setup)
    with patch.object(hass.config_entries, "async_setup", setup):
        assert await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert call(paused.entry_id) in setup.await_args_list
    assert DOMAIN not in hass.data


async def test_a_plain_reload_keeps_the_pause(hass: HomeAssistant, bluesight) -> None:
    """An options edit reloads the entry; the pause it finds again is the one
    it left, and the paused integration is not set up behind its back."""
    entry, paused = bluesight
    ledger = hass.data[DOMAIN][DATA_LEDGER]
    setup = AsyncMock(side_effect=hass.config_entries.async_setup)
    with patch.object(hass.config_entries, "async_setup", setup):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert call(paused.entry_id) not in setup.await_args_list
    assert entry.runtime_data.ledger is ledger
    assert ledger.entry_paused(paused.entry_id)
