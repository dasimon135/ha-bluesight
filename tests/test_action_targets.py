"""Which button restarts a proxy and which integration owns a device.

Both rules refuse rather than guess: pressing the wrong button can wipe a
proxy's bonds, and reloading or pausing the wrong integration stops devices
nobody asked about.
"""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.bluesight.device_index import (
    ble_addresses,
    device_owner_entry,
    owner_entry,
    owner_of_address,
    registry_devices,
    restart_button,
)

RESTART = ("button.atome_restart", "restart", "Restart", "D0:CF:13:0F:05:58/0/button/Restart")


def test_the_one_restart_button_is_found():
    assert restart_button([RESTART]) == "button.atome_restart"


def test_safe_mode_and_factory_reset_buttons_are_never_picked():
    entities = [
        RESTART,
        ("button.atome_safe_mode_boot", "restart", "Safe Mode Boot", "x/button/safe_mode"),
        ("button.atome_factory_reset", "restart", "Factory reset", "x/button/factory_reset"),
    ]
    assert restart_button(entities) == "button.atome_restart"


def test_a_factory_reset_named_innocently_is_caught_by_its_unique_id():
    entities = [("button.atome_reset", "restart", "Reset", "x/button/factory_reset")]
    assert restart_button(entities) is None


def test_two_plain_restart_buttons_are_ambiguous():
    other = ("button.atome_reboot", "restart", "Reboot", "x/button/reboot")
    assert restart_button([RESTART, other]) is None


def test_no_restart_button_gives_none():
    assert restart_button([]) is None
    assert restart_button([("button.atome_identify", "identify", "Identify", "x")]) is None


def test_a_non_button_entity_of_class_restart_is_ignored():
    entities = [("switch.atome_restart", "restart", "Restart", "x/switch/restart")]
    assert restart_button(entities) is None


def test_the_registry_primary_entry_owns_the_device():
    assert owner_entry(["b", "a"], "b") == "b"


def test_a_single_entry_owns_the_device():
    assert owner_entry(["a"], None) == "a"


def test_two_entries_and_no_primary_are_ambiguous():
    assert owner_entry(["a", "b"], None) is None


def test_a_primary_not_among_the_entries_falls_back_to_the_single_entry_rule():
    assert owner_entry(["a"], "zz") == "a"
    assert owner_entry(["a", "b"], "zz") is None


def test_no_entry_owns_nothing():
    assert owner_entry([], None) is None


# --- who owns a Bluetooth address, across registry versions -------------------
#
# Home Assistant 2026.8 restricted a device to one config entry
# (`config_entry_id`) and split every older composite device into one device per
# integration, each keeping a copy of the identifiers and connections. One BLE
# address can therefore sit on several devices of different integrations. Before
# 2026.8 a device carried a set (`config_entries`) and a `primary_config_entry`.

BT = "bluetooth"
ADDR = "AA:BB:CC:DD:EE:01"


def _new(entry, *, connections=(), identifiers=()):
    """A device as Home Assistant 2026.8 and later store it."""
    return SimpleNamespace(
        config_entry_id=entry,
        connections=set(connections),
        identifiers=set(identifiers),
    )


class _Old:
    """A device as Home Assistant before 2026.8 stores it."""

    def __init__(self, entries, primary=None, *, connections=(), identifiers=()):
        self.config_entries = set(entries)
        self.primary_config_entry = primary
        self.connections = set(connections)
        self.identifiers = set(identifiers)


class _Deprecated(SimpleNamespace):
    """2026.8+: reading `config_entries` is deprecated and logs a warning."""

    @property
    def config_entries(self):
        raise AssertionError("config_entries read on a 2026.8+ device")


def test_a_current_device_is_owned_by_its_one_entry_without_the_deprecated_read():
    device = _Deprecated(config_entry_id="e1", connections=set(), identifiers=set())
    assert device_owner_entry(device) == "e1"


def test_an_older_device_keeps_the_primary_rule():
    assert device_owner_entry(_Old(["a", "b"], "b")) == "b"
    assert device_owner_entry(_Old(["a", "b"])) is None


def test_the_ble_addresses_are_bluetooth_connections_and_mac_identifiers():
    device = _new(
        "e1",
        connections={(BT, ADDR.lower()), ("mac", "11:22:33:44:55:66")},
        identifiers={("daikin_madoka", "AA:BB:CC:DD:EE:02"), ("x", "service")},
    )
    assert ble_addresses(device, BT) == {ADDR, "AA:BB:CC:DD:EE:02"}


def test_an_address_on_one_device_is_owned_by_its_entry():
    devices = [_new("madoka", identifiers={("daikin_madoka", ADDR)}), _new("other")]
    assert owner_of_address(devices, ADDR.lower(), BT) == "madoka"


def test_an_address_split_across_two_integrations_is_refused():
    """The 2026.8 split: the same address on a device of each integration.
    Reloading or pausing whichever the registry lists last is a guess."""
    devices = [
        _new("madoka", identifiers={("daikin_madoka", ADDR)}),
        _new("bluesight", connections={(BT, ADDR)}),
    ]
    assert owner_of_address(devices, ADDR, BT) is None


def test_two_devices_of_the_same_integration_still_have_one_owner():
    devices = [
        _new("madoka", identifiers={("daikin_madoka", ADDR)}),
        _new("madoka", connections={(BT, ADDR)}),
    ]
    assert owner_of_address(devices, ADDR, BT) == "madoka"


def test_an_ambiguous_older_device_makes_the_address_ambiguous():
    devices = [_Old(["a", "b"], connections={(BT, ADDR)})]
    assert owner_of_address(devices, ADDR, BT) is None


def test_an_address_no_device_carries_has_no_owner():
    assert owner_of_address([_new("e1")], ADDR, BT) is None


# --- reading the whole registry ------------------------------------------------


class _Entries:
    """`registry.devices` on a core that iterates it as the entries and logs
    a deprecation for any mapping use."""

    def __init__(self, entries):
        self._entries = list(entries)

    def __iter__(self):
        return iter(self._entries)

    def values(self):
        raise AssertionError("mapping use of registry.devices is deprecated")

    def __getitem__(self, key):
        raise AssertionError("mapping use of registry.devices is deprecated")


def test_the_registry_is_iterated_where_it_iterates_as_entries():
    a, b = _new("e1"), _new("e2")
    assert registry_devices(SimpleNamespace(devices=_Entries([a, b]))) == [a, b]


def test_an_older_registry_iterating_as_ids_is_looked_up():
    a, b = _new("e1"), _new("e2")
    registry = SimpleNamespace(devices={"id-a": a, "id-b": b})
    assert registry_devices(registry) == [a, b]


def test_an_empty_registry_is_empty_either_way():
    assert registry_devices(SimpleNamespace(devices={})) == []
    assert registry_devices(SimpleNamespace(devices=_Entries([]))) == []
