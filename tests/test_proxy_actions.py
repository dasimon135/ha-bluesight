"""The code that acts: each action on success and on every refusal.

Needs the ``hass`` fixture, so it runs on CI/Linux only (see
``test_config_flow``). The registries, the config entries and the
``button.press`` service are Home Assistant's own; the coordinator is a stand-in
carrying only what :mod:`.proxy_actions` reads from it, so these tests are
about the acting and not about the snapshot. Config-entry operations are
patched: what is asserted is which entry BlueSight asks Home Assistant to
reload, unload or set up, not Home Assistant's lifecycle machinery.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component.plugins")

from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from custom_components.bluesight import proxy_actions
from custom_components.bluesight.action_ledger import ActionLedger
from custom_components.bluesight.incident_policy import remedy_for
from custom_components.bluesight.model import Incident, IncidentKind, ProxySlots
from custom_components.bluesight.remedy_issues import remedy_placeholders
from custom_components.bluesight.window import FailureWindow
from homeassistant.config_entries import ConfigEntryState, OperationNotAllowed
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

DEV = "AA:BB:CC:DD:EE:01"
DEV2 = "AA:BB:CC:DD:EE:02"
PROXY = "D0:CF:13:0F:05:5A"
GHOST = Incident(IncidentKind.GHOST_SLOT, DEV, [PROXY])


class _Coordinator:
    """What proxy_actions reads off the real coordinator, and nothing else."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.ledger = ActionLedger(lambda: self.now)
        self.storm_window = FailureWindow(300, 5, clock=lambda: self.now)
        self.proxies: dict[str, str] = {}
        self.data = SimpleNamespace(
            incidents=[GHOST],
            proxy_display_names={PROXY: "Atome Buanderie"},
            device_names={DEV: "Madoka salon"},
            proxies=[ProxySlots(PROXY, "Atome Buanderie", 3, 1, [DEV, DEV2])],
        )
        self.async_request_refresh = AsyncMock()

    def proxy_device_id_for(self, source, *, from_snapshot=False):
        return self.proxies.get(source)


@pytest.fixture
def world(hass: HomeAssistant):
    """An owner integration with two thermostats, and a proxy with one plain
    restart button beside a factory-reset one."""
    coordinator = _Coordinator()
    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    owner = MockConfigEntry(domain="fake_owner", title="Madoka")
    owner.add_to_hass(hass)
    for address in (DEV, DEV2):
        devices.async_get_or_create(
            config_entry_id=owner.entry_id,
            connections={(dr.CONNECTION_BLUETOOTH, address)},
            name=f"Thermostat {address[-2:]}",
        )

    esphome = MockConfigEntry(
        domain="esphome", title="Atome Buanderie", data={"device_name": "atome-buanderie"}
    )
    esphome.add_to_hass(hass)
    proxy = devices.async_get_or_create(
        config_entry_id=esphome.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "d0:cf:13:0f:05:58")},
        name="atomebuanderie",
    )
    coordinator.proxies[PROXY] = proxy.id
    restart = entities.async_get_or_create(
        "button", "esphome", "D0:CF:13:0F:05:58/0/button/Restart",
        config_entry=esphome, device_id=proxy.id,
        original_device_class="restart", original_name="Restart",
    )
    entities.async_get_or_create(
        "button", "esphome", "D0:CF:13:0F:05:58/0/button/factory_reset",
        config_entry=esphome, device_id=proxy.id,
        original_device_class="restart", original_name="Factory reset",
    )
    # What a button that was never pressed reads while its proxy is online.
    hass.states.async_set(restart.entity_id, "unknown")
    return SimpleNamespace(
        hass=hass, coordinator=coordinator, owner=owner,
        restart=restart.entity_id, proxy_device=proxy.id, esphome=esphome,
    )


async def _refused(coro) -> ServiceValidationError:
    with pytest.raises(ServiceValidationError) as info:
        await coro
    assert info.value.translation_domain == "bluesight"
    return info.value


# --- restart ----------------------------------------------------------------


async def test_restart_presses_the_plain_restart_button(world) -> None:
    presses = async_mock_service(world.hass, "button", "press")
    await proxy_actions.async_restart_proxy(
        world.hass, world.coordinator, PROXY.lower(), incident_key=GHOST.key
    )
    assert [c.data for c in presses] == [{"entity_id": world.restart}]
    assert world.coordinator.ledger.reboot_expected(PROXY)
    world.coordinator.async_request_refresh.assert_awaited_once()


async def test_the_restart_is_booked_before_the_button_is_pressed(world) -> None:
    """The proxy drops off the bus as the press lands; its reboot must already
    read as expected when the scanner removal arrives."""
    seen: list[bool] = []

    async def _press(call):
        seen.append(world.coordinator.ledger.reboot_expected(PROXY))

    world.hass.services.async_register("button", "press", _press)
    await proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    assert seen == [True]


async def test_an_action_for_a_resolved_incident_does_nothing(world) -> None:
    presses = async_mock_service(world.hass, "button", "press")
    err = await _refused(
        proxy_actions.async_restart_proxy(
            world.hass, world.coordinator, PROXY, incident_key="ghost_slot:gone:x"
        )
    )
    assert err.translation_key == "incident_resolved"
    assert presses == []
    assert not world.coordinator.ledger.reboot_expected(PROXY)


async def test_a_proxy_without_a_device_is_refused(world) -> None:
    err = await _refused(
        proxy_actions.async_restart_proxy(
            world.hass, world.coordinator, "11:22:33:44:55:66"
        )
    )
    assert err.translation_key == "proxy_unknown"
    assert err.translation_placeholders == {"source": "11:22:33:44:55:66"}


async def test_a_proxy_without_a_single_restart_button_is_refused(world) -> None:
    er.async_get(world.hass).async_remove(world.restart)
    err = await _refused(
        proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    )
    assert err.translation_key == "no_restart_button"
    assert err.translation_placeholders == {"proxy": "Atome Buanderie"}


@pytest.mark.parametrize("state", ["unavailable", None])
async def test_a_restart_button_that_cannot_be_pressed_is_refused(world, state) -> None:
    """Home Assistant skips an entity that is unavailable, or has no state at
    all (disabled, or ESPHome not loaded), without raising. The press then did
    nothing, was reported as done, and left the proxy ten minutes of cooldown
    for a restart that never happened."""
    if state is None:
        world.hass.states.async_remove(world.restart)
    else:
        world.hass.states.async_set(world.restart, state)
    presses = async_mock_service(world.hass, "button", "press")
    err = await _refused(
        proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    )
    assert err.translation_key == "restart_unavailable"
    assert err.translation_placeholders == {"proxy": "Atome Buanderie"}
    assert presses == []
    assert world.coordinator.ledger.restart_cooldown_left(PROXY) is None


async def test_a_proxy_still_rebooting_reports_the_cooldown(world) -> None:
    """Its button is unavailable because BlueSight just pressed it: "wait nine
    minutes" explains that, "the proxy is offline" would not."""
    async_mock_service(world.hass, "button", "press")
    await proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    world.hass.states.async_set(world.restart, "unavailable")
    err = await _refused(
        proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    )
    assert err.translation_key == "restart_cooldown"


async def test_a_second_restart_inside_the_cooldown_says_how_long_to_wait(world) -> None:
    presses = async_mock_service(world.hass, "button", "press")
    await proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    world.coordinator.now += 61
    err = await _refused(
        proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)
    )
    assert err.translation_key == "restart_cooldown"
    # 600 s cooldown, 61 s gone: 539 s left, rounded up to 9 minutes.
    assert err.translation_placeholders == {"proxy": "Atome Buanderie", "minutes": "9"}
    assert len(presses) == 1


# --- owner lookup -----------------------------------------------------------


async def test_a_device_with_no_known_owner_is_refused(world) -> None:
    err = await _refused(
        proxy_actions.async_reload_owner(world.hass, world.coordinator, "11:11:11:11:11:11")
    )
    assert err.translation_key == "owner_unknown"


async def test_a_device_owned_by_bluesight_itself_is_refused(world) -> None:
    ours = MockConfigEntry(domain="bluesight", title="BlueSight")
    ours.add_to_hass(world.hass)
    dr.async_get(world.hass).async_get_or_create(
        config_entry_id=ours.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, "22:22:22:22:22:22")},
    )
    err = await _refused(
        proxy_actions.async_pause_owner(world.hass, world.coordinator, "22:22:22:22:22:22")
    )
    assert err.translation_key == "owner_is_bluesight"


# --- reload -----------------------------------------------------------------


async def test_reload_reloads_the_owner_and_quiets_all_its_devices(world) -> None:
    with patch.object(
        world.hass.config_entries, "async_reload", AsyncMock(return_value=True)
    ) as reload:
        await proxy_actions.async_reload_owner(world.hass, world.coordinator, DEV)
    reload.assert_awaited_once_with(world.owner.entry_id)
    assert world.coordinator.ledger.quiet_addresses() == {DEV, DEV2}
    world.coordinator.async_request_refresh.assert_awaited_once()


async def test_reload_of_a_paused_owner_is_refused(world) -> None:
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV, DEV2])
    err = await _refused(
        proxy_actions.async_reload_owner(world.hass, world.coordinator, DEV)
    )
    assert err.translation_key == "owner_paused"
    assert err.translation_placeholders == {"owner": "Madoka"}


async def test_a_restart_that_never_left_is_not_left_on_record(world) -> None:
    """The press is booked first, so a press that raises has to be taken back.

    Left on record it meant ten minutes of cooldown, and five during which a
    real reboot or outage of that proxy was read as the one BlueSight asked
    for, when nothing had been restarted.
    """
    async def _press(call):
        raise HomeAssistantError("the proxy is unreachable")

    world.hass.services.async_register("button", "press", _press)
    with pytest.raises(HomeAssistantError):
        await proxy_actions.async_restart_proxy(world.hass, world.coordinator, PROXY)

    assert not world.coordinator.ledger.reboot_expected(PROXY)
    assert world.coordinator.ledger.restart_cooldown_left(PROXY) is None


# --- pause and resume -------------------------------------------------------


async def test_pause_unloads_the_owner_and_forgets_its_storm(world) -> None:
    for _ in range(5):
        world.coordinator.storm_window.record(DEV)
    with patch.object(
        world.hass.config_entries, "async_unload", AsyncMock(return_value=True)
    ) as unload:
        await proxy_actions.async_pause_owner(world.hass, world.coordinator, DEV)
    unload.assert_awaited_once_with(world.owner.entry_id)
    assert world.coordinator.ledger.entry_paused(world.owner.entry_id)
    assert world.coordinator.ledger.quiet_addresses() == {DEV, DEV2}
    assert world.coordinator.storm_window.count(DEV) == 0


async def test_pausing_twice_is_refused(world) -> None:
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV])
    err = await _refused(
        proxy_actions.async_pause_owner(world.hass, world.coordinator, DEV)
    )
    assert err.translation_key == "owner_paused"


async def test_a_failed_unload_is_not_left_on_record_as_a_pause(world) -> None:
    with patch.object(
        world.hass.config_entries, "async_unload", AsyncMock(return_value=False)
    ):
        err = await _refused(
            proxy_actions.async_pause_owner(world.hass, world.coordinator, DEV)
        )
    assert err.translation_key == "pause_failed"
    assert not world.coordinator.ledger.entry_paused(world.owner.entry_id)


async def test_an_unload_that_raises_is_not_left_on_record_as_a_pause(world) -> None:
    """Home Assistant refuses, by raising, to unload an entry it is still
    setting up, which is what a BLE integration retrying its connection is.

    The pause was already written, and only a False answer took it back: the
    ledger then held a pause for an integration that was running, its storm
    stayed muted, and the Repair that asked for the pause ended in an unknown
    error.
    """
    for _ in range(5):
        world.coordinator.storm_window.record(DEV)
    with patch.object(
        world.hass.config_entries, "async_unload",
        AsyncMock(side_effect=OperationNotAllowed("setup in progress")),
    ):
        err = await _refused(
            proxy_actions.async_pause_owner(world.hass, world.coordinator, DEV)
        )

    assert err.translation_key == "pause_failed"
    assert not world.coordinator.ledger.entry_paused(world.owner.entry_id)
    assert world.coordinator.ledger.quiet_addresses() == set()
    # The storm is still what it was: nothing was paused.
    assert world.coordinator.storm_window.count(DEV) == 5


async def test_resume_sets_the_owner_up_again(world) -> None:
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV, DEV2])
    world.coordinator.storm_window.record(DEV)
    with patch.object(
        world.hass.config_entries, "async_setup", AsyncMock(return_value=True)
    ) as setup:
        await proxy_actions.async_resume_owner(world.hass, world.coordinator, DEV2)
    setup.assert_awaited_once_with(world.owner.entry_id)
    assert not world.coordinator.ledger.entry_paused(world.owner.entry_id)
    assert world.coordinator.storm_window.count(DEV) == 0


async def test_resuming_an_owner_that_is_not_paused_is_refused(world) -> None:
    err = await _refused(
        proxy_actions.async_resume_owner(world.hass, world.coordinator, DEV)
    )
    assert err.translation_key == "owner_not_paused"
    assert err.translation_placeholders == {"owner": "Madoka"}


# --- describe ---------------------------------------------------------------


async def test_describe_proxy_offers_a_restart_and_counts_its_devices(world) -> None:
    assert proxy_actions.describe_proxy(world.hass, world.coordinator, PROXY) == {
        "restart": True, "reason": "", "devices": 2,
    }
    world.coordinator.ledger.record_restart(PROXY)
    assert proxy_actions.describe_proxy(world.hass, world.coordinator, PROXY) == {
        "restart": False, "reason": "restart_cooldown", "devices": 2,
    }


async def test_describe_device_names_its_owner_and_says_if_paused(world) -> None:
    assert proxy_actions.describe_device(world.hass, world.coordinator, DEV) == {
        "owner": "Madoka", "paused": False, "devices": 2, "reason": "",
        "disconnect": [],
    }
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV, DEV2])
    assert proxy_actions.describe_device(world.hass, world.coordinator, DEV)["paused"]
    assert proxy_actions.describe_device(
        world.hass, world.coordinator, "11:11:11:11:11:11"
    ) == {"owner": "", "paused": False, "devices": 0, "reason": "owner_unknown", "disconnect": []}


# --- what the remedy Repair says --------------------------------------------


async def test_the_restart_repair_counts_the_other_devices_it_drops(world) -> None:
    """The proxy holds DEV and DEV2; the incident is about DEV, so a restart
    drops one other device."""
    remedy = remedy_for(GHOST)
    assert remedy_placeholders(world.hass, world.coordinator, GHOST, remedy) == {
        "proxy": "Atome Buanderie", "devices": "1",
    }


async def test_a_stalled_proxy_repair_counts_every_device_it_serves(world) -> None:
    stalled = Incident(IncidentKind.PROXY_STALLED, PROXY, [PROXY])
    said = remedy_placeholders(
        world.hass, world.coordinator, stalled, remedy_for(stalled)
    )
    assert said["devices"] == "2"


async def test_no_restart_repair_without_a_restart_button(world) -> None:
    er.async_get(world.hass).async_remove(world.restart)
    assert remedy_placeholders(
        world.hass, world.coordinator, GHOST, remedy_for(GHOST)
    ) is None


async def test_a_restart_in_its_cooldown_is_still_offered(world) -> None:
    """Its refusal passes, and says when."""
    world.coordinator.ledger.record_restart(PROXY)
    assert remedy_placeholders(
        world.hass, world.coordinator, GHOST, remedy_for(GHOST)
    ) is not None


async def test_the_pause_repair_names_the_device_its_owner_and_their_count(world) -> None:
    storm = Incident(IncidentKind.STORM, DEV, [])
    assert remedy_placeholders(
        world.hass, world.coordinator, storm, remedy_for(storm)
    ) == {"device": "Madoka salon", "owner": "Madoka", "devices": "2"}


async def test_no_pause_repair_without_a_single_owner_or_once_paused(world) -> None:
    orphan = Incident(IncidentKind.STORM, "11:11:11:11:11:11", [])
    assert remedy_placeholders(
        world.hass, world.coordinator, orphan, remedy_for(orphan)
    ) is None
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV, DEV2])
    storm = Incident(IncidentKind.STORM, DEV, [])
    assert remedy_placeholders(
        world.hass, world.coordinator, storm, remedy_for(storm)
    ) is None


async def test_resuming_an_owner_reloaded_meanwhile_only_forgets_the_pause(world) -> None:
    """Reloaded from its own page while paused: it is running again, and
    setting up a loaded entry raises."""
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV, DEV2])
    world.owner.mock_state(world.hass, ConfigEntryState.LOADED)
    with patch.object(
        world.hass.config_entries, "async_setup", AsyncMock(return_value=True)
    ) as setup:
        await proxy_actions.async_resume_owner(world.hass, world.coordinator, DEV)
    setup.assert_not_awaited()
    assert not world.coordinator.ledger.entry_paused(world.owner.entry_id)


async def test_resume_all_ends_every_pause(world) -> None:
    other = MockConfigEntry(domain="fake_owner", title="Other")
    other.add_to_hass(world.hass)
    ledger = world.coordinator.ledger
    ledger.pause(world.owner.entry_id, [DEV, DEV2])
    ledger.pause(other.entry_id, ["CC:CC:CC:CC:CC:CC"])
    ledger.pause("deleted_meanwhile", ["DD:DD:DD:DD:DD:DD"])
    with patch.object(
        world.hass.config_entries, "async_setup", AsyncMock(return_value=True)
    ) as setup:
        await proxy_actions.async_resume_all(world.hass, ledger)
    assert sorted(c.args[0] for c in setup.await_args_list) == sorted(
        [world.owner.entry_id, other.entry_id]
    )
    assert ledger.paused_entries() == {}


async def test_an_address_two_integrations_declare_is_refused(world) -> None:
    """Home Assistant 2026.8 keeps one device per integration, so a second
    integration declaring DEV gets a device of its own carrying the same
    address. Neither may be reloaded or paused on a guess."""
    if "config_entry_id" not in {a.name for a in dr.DeviceEntry.__attrs_attrs__}:
        pytest.skip("before 2026.8 the registry merges both into one device")
    other = MockConfigEntry(domain="other_ble", title="Other")
    other.add_to_hass(world.hass)
    dr.async_get(world.hass).async_get_or_create(
        config_entry_id=other.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, DEV)},
    )
    err = await _refused(
        proxy_actions.async_pause_owner(world.hass, world.coordinator, DEV)
    )
    assert err.translation_key == "owner_unknown"


async def test_describe_paused_lists_each_paused_owner_once(world) -> None:
    assert proxy_actions.describe_paused(world.hass, world.coordinator.ledger) == []
    world.coordinator.ledger.pause(world.owner.entry_id, [DEV, DEV2])
    world.coordinator.ledger.pause("deleted_meanwhile", ["DD:DD:DD:DD:DD:DD"])
    assert proxy_actions.describe_paused(world.hass, world.coordinator.ledger) == [
        # An entry deleted while paused has nothing left to set up, so it is
        # not offered: its Resume could only be refused.
        {"owner": "Madoka", "address": DEV, "devices": 2},
    ]


# --- closing one connection -------------------------------------------------

ACTION = "atome_buanderie_bluesight_disconnect"


async def test_disconnect_calls_the_nodes_own_action(world) -> None:
    """Named after the node ("atome-buanderie"), never after the title."""
    calls = async_mock_service(world.hass, "esphome", ACTION)
    await proxy_actions.async_disconnect_device(
        world.hass, world.coordinator, PROXY.lower(), DEV.lower(), GHOST.key
    )
    assert [c.data for c in calls] == [{"address": DEV}]
    ledger = world.coordinator.ledger
    assert ledger.quiet_addresses() == {DEV}
    assert ledger.disconnect_tried(PROXY, DEV)
    # The link is not down yet: a snapshot now would still see the slot.
    world.coordinator.async_request_refresh.assert_not_awaited()


async def test_the_disconnect_is_booked_before_it_is_sent(world) -> None:
    seen: list[set[str]] = []

    async def _disconnect(call):
        seen.append(world.coordinator.ledger.quiet_addresses())

    world.hass.services.async_register("esphome", ACTION, _disconnect)
    await proxy_actions.async_disconnect_device(
        world.hass, world.coordinator, PROXY, DEV
    )
    assert seen == [{DEV}]


async def test_a_proxy_without_the_action_is_refused(world) -> None:
    async_mock_service(world.hass, "esphome", "another_node_bluesight_disconnect")
    err = await _refused(
        proxy_actions.async_disconnect_device(world.hass, world.coordinator, PROXY, DEV)
    )
    assert err.translation_key == "disconnect_unsupported"
    assert err.translation_placeholders == {"proxy": "Atome Buanderie"}
    assert world.coordinator.ledger.quiet_addresses() == set()


async def test_disconnect_refuses_an_unknown_proxy_and_a_resolved_incident(world) -> None:
    calls = async_mock_service(world.hass, "esphome", ACTION)
    err = await _refused(
        proxy_actions.async_disconnect_device(
            world.hass, world.coordinator, "11:11:11:11:11:11", DEV
        )
    )
    assert err.translation_key == "proxy_unknown"
    err = await _refused(
        proxy_actions.async_disconnect_device(
            world.hass, world.coordinator, PROXY, DEV, "ghost_slot:gone"
        )
    )
    assert err.translation_key == "incident_resolved"
    assert calls == []


async def test_a_device_the_proxy_does_not_hold_is_refused(world) -> None:
    calls = async_mock_service(world.hass, "esphome", ACTION)
    err = await _refused(
        proxy_actions.async_disconnect_device(
            world.hass, world.coordinator, PROXY, "11:11:11:11:11:11"
        )
    )
    assert err.translation_key == "device_not_on_proxy"
    assert calls == []


async def test_a_proxy_that_does_not_answer_leaves_nothing_on_record(world) -> None:
    async def _fail(call):
        raise HomeAssistantError("not connected")

    world.hass.services.async_register("esphome", ACTION, _fail)
    err = await _refused(
        proxy_actions.async_disconnect_device(world.hass, world.coordinator, PROXY, DEV)
    )
    assert err.translation_key == "disconnect_failed"
    assert world.coordinator.ledger.quiet_addresses() == set()
    assert not world.coordinator.ledger.disconnect_tried(PROXY, DEV)


async def test_the_disconnect_is_offered_once_then_gives_way_to_the_restart(world) -> None:
    def remedy():
        return remedy_for(
            GHOST,
            lambda s, a: proxy_actions.can_disconnect(
                world.hass, world.coordinator, s, a
            ),
        )

    assert remedy().action == "restart_proxy"
    async_mock_service(world.hass, "esphome", ACTION)
    assert remedy().action == "disconnect_device"
    assert remedy_placeholders(world.hass, world.coordinator, GHOST, remedy()) == {
        "device": "Madoka salon", "proxy": "Atome Buanderie",
    }
    await proxy_actions.async_disconnect_device(
        world.hass, world.coordinator, PROXY, DEV
    )
    assert remedy().action == "restart_proxy"


async def test_the_card_may_disconnect_even_a_device_nobody_owns(world) -> None:
    async_mock_service(world.hass, "esphome", ACTION)
    orphan = "11:11:11:11:11:11"
    world.coordinator.data.proxies[0].allocated.append(orphan)
    for address in (DEV, orphan):
        said = proxy_actions.describe_device(world.hass, world.coordinator, address)
        assert said["disconnect"] == [
            {"source": PROXY, "proxy": "Atome Buanderie", "send_back": ""}
        ]
    assert said["owner"] == ""


# --- sending a device back to its usual proxy --------------------------------

USUAL = "14:2B:2F:A0:34:4A"


def _send_back(world) -> str:
    said = proxy_actions.describe_device(world.hass, world.coordinator, DEV)
    return said["disconnect"][0]["send_back"]


def _put_away(world, *, free=2, key_missing=False) -> None:
    usual = {"source": USUAL, "name": "AtomeMesh", "key_missing": key_missing}
    world.coordinator.data.proxies = [
        ProxySlots(PROXY, "Atome Buanderie", 3, 1, [DEV, DEV2], usuals={DEV: usual}),
        ProxySlots(USUAL, "AtomeMesh", 2, free, []),
    ]


async def test_a_device_away_may_be_sent_back(world) -> None:
    async_mock_service(world.hass, "esphome", ACTION)
    _put_away(world)
    assert _send_back(world) == "AtomeMesh"


async def test_not_to_a_full_proxy_nor_to_one_without_its_key(world) -> None:
    async_mock_service(world.hass, "esphome", ACTION)
    _put_away(world, free=0)
    assert _send_back(world) == ""
    _put_away(world, key_missing=True)
    assert _send_back(world) == ""


async def test_sending_back_is_not_offered_again_for_half_an_hour(world) -> None:
    async_mock_service(world.hass, "esphome", ACTION)
    _put_away(world)
    await proxy_actions.async_disconnect_device(
        world.hass, world.coordinator, PROXY, DEV
    )
    assert _send_back(world) == ""
    world.coordinator.now += 1801
    assert _send_back(world) == "AtomeMesh"


async def test_offering_the_disconnect_reads_the_snapshot_not_the_registry(world) -> None:
    """The offer is worked out for every open incident on every snapshot, twice
    (the Repair, then the event). Each time used to index the whole device
    registry again; the snapshot that just ran already holds the answer."""
    asked: list[bool] = []
    plain = world.coordinator.proxy_device_id_for

    def _lookup(source, *, from_snapshot=False):
        asked.append(from_snapshot)
        return plain(source)

    world.coordinator.proxy_device_id_for = _lookup
    async_mock_service(world.hass, "esphome", ACTION)

    assert proxy_actions.can_disconnect(world.hass, world.coordinator, PROXY, DEV)
    assert asked == [True]

    # A person's click still reads the registry as it is now.
    await proxy_actions.async_disconnect_device(
        world.hass, world.coordinator, PROXY, DEV
    )
    assert asked[1:] and not any(asked[1:])
