"""The network actions: admin only, and wired to `proxy_actions`.

Needs the ``hass`` fixture, so it runs on CI/Linux only (see
``test_config_flow``). The acting itself is tested in ``test_proxy_actions``;
here the actions are registered without setting the whole integration up, and
`proxy_actions` is patched, so what is asserted is who may call them and what
reaches the code that acts.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component.plugins")

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bluesight import _async_register_services, _shared_ledger
from custom_components.bluesight.api import async_register_commands
from custom_components.bluesight.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component

SOURCE = "D0:CF:13:0F:05:5A"
ADDR = "AA:BB:CC:DD:EE:01"

#: action -> (its data, the proxy_actions function, the arguments it receives
#: after hass and the coordinator).
CALLS = {
    "restart_proxy": (
        {"source": SOURCE, "incident_key": "k"}, "async_restart_proxy", (SOURCE, "k"),
    ),
    "disconnect_device": (
        {"source": SOURCE, "address": ADDR, "incident_key": "k"},
        "async_disconnect_device", (SOURCE, ADDR, "k"),
    ),
    "reload_owner": (
        {"address": ADDR, "incident_key": "k"}, "async_reload_owner", (ADDR, "k"),
    ),
    "pause_owner": ({"address": ADDR}, "async_pause_owner", (ADDR, None)),
    "resume_owner": ({"address": ADDR}, "async_resume_owner", (ADDR,)),
}


@pytest.fixture
def coordinator(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = object()
    _async_register_services(hass)
    return entry.runtime_data


@pytest.mark.parametrize("action", sorted(CALLS))
async def test_a_non_admin_user_is_refused(
    hass: HomeAssistant, coordinator, hass_read_only_user, action
) -> None:
    data, function, _ = CALLS[action]
    with patch(
        f"custom_components.bluesight.proxy_actions.{function}", AsyncMock()
    ) as acted, pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, action, data, blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    acted.assert_not_awaited()


@pytest.mark.parametrize("action", sorted(CALLS))
async def test_an_admin_call_reaches_proxy_actions(
    hass: HomeAssistant, coordinator, hass_admin_user, action
) -> None:
    data, function, args = CALLS[action]
    with patch(
        f"custom_components.bluesight.proxy_actions.{function}", AsyncMock()
    ) as acted:
        await hass.services.async_call(
            DOMAIN, action, data, blocking=True,
            context=Context(user_id=hass_admin_user.id),
        )
    acted.assert_awaited_once_with(hass, coordinator, *args)


async def test_a_non_admin_user_cannot_forget_a_proxy(
    hass: HomeAssistant, coordinator, hass_read_only_user
) -> None:
    """Forgetting a proxy deletes its BlueSight device, entities included.

    It was the one action registered without the admin check, so any user who
    could call a service could delete the device of whichever proxy happened
    to be offline (an OTA, a Wi-Fi drop).
    """
    with patch(
        "custom_components.bluesight.async_retire_proxy", AsyncMock(return_value=True)
    ) as retired, pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "forget_proxy", {"source": SOURCE}, blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    retired.assert_not_awaited()


async def test_an_admin_and_an_automation_can_forget_a_proxy(
    hass: HomeAssistant, coordinator, hass_admin_user
) -> None:
    """An automation runs without a user, and must keep working."""
    with patch(
        "custom_components.bluesight.async_retire_proxy", AsyncMock(return_value=True)
    ) as retired:
        for context in (Context(user_id=hass_admin_user.id), Context()):
            await hass.services.async_call(
                DOMAIN, "forget_proxy", {"source": SOURCE}, blocking=True,
                context=context,
            )
    assert retired.await_count == 2


async def test_registering_twice_is_harmless(hass: HomeAssistant, coordinator) -> None:
    """Setup registers on every load, and an options edit reloads the entry."""
    _async_register_services(hass)
    for action in (*CALLS, "forget_proxy"):
        assert hass.services.has_service(DOMAIN, action)


# --- the ledger outlives the entry, until the entry is deleted --------------


async def test_the_ledger_outlives_an_entry_reload(hass: HomeAssistant) -> None:
    """A reload builds a new coordinator; it must find the same pauses."""
    assert _shared_ledger(hass) is _shared_ledger(hass)


async def test_deleting_bluesight_resumes_every_paused_integration(
    hass: HomeAssistant, enable_custom_integrations
) -> None:
    """Through Home Assistant's own removal, so the hook is proven called and
    not only callable."""
    ours = MockConfigEntry(domain=DOMAIN)
    ours.add_to_hass(hass)
    paused = MockConfigEntry(domain="fake_owner", title="Madoka")
    paused.add_to_hass(hass)
    _shared_ledger(hass).pause(paused.entry_id, [ADDR])
    with patch.object(
        hass.config_entries, "async_setup", AsyncMock(return_value=True)
    ) as setup:
        await hass.config_entries.async_remove(ours.entry_id)
    setup.assert_awaited_once_with(paused.entry_id)
    assert DOMAIN not in hass.data


async def test_without_a_pause_deleting_bluesight_sets_nothing_up(
    hass: HomeAssistant, enable_custom_integrations
) -> None:
    ours = MockConfigEntry(domain=DOMAIN)
    ours.add_to_hass(hass)
    with patch.object(
        hass.config_entries, "async_setup", AsyncMock(return_value=True)
    ) as setup:
        await hass.config_entries.async_remove(ours.entry_id)
    setup.assert_not_awaited()


# --- the card's question, over a real WebSocket -----------------------------


async def test_the_card_asks_over_the_websocket_and_is_told_it_is_admin(
    hass: HomeAssistant, coordinator, hass_ws_client
) -> None:
    assert await async_setup_component(hass, "websocket_api", {})
    async_register_commands(hass)
    client = await hass_ws_client(hass)
    with patch(
        "custom_components.bluesight.proxy_actions.describe_proxy",
        return_value={"restart": True, "reason": "", "devices": 2},
    ) as described:
        await client.send_json(
            {"id": 1, "type": "bluesight/actions", "source": SOURCE}
        )
        reply = await client.receive_json()
    assert reply["success"], reply
    assert reply["result"] == {"restart": True, "reason": "", "devices": 2, "admin": True}
    assert described.call_args.args[1:] == (coordinator, SOURCE)

    # Asking about a proxy and a device at once is refused by the schema.
    await client.send_json(
        {"id": 2, "type": "bluesight/actions", "source": SOURCE, "address": ADDR}
    )
    reply = await client.receive_json()
    assert not reply["success"]
    assert reply["error"]["code"] == "invalid_format"
