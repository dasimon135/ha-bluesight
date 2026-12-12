"""Which button restarts a proxy and which integration owns a device.

Both rules refuse rather than guess: pressing the wrong button can wipe a
proxy's bonds, and reloading or pausing the wrong integration stops devices
nobody asked about.
"""
from __future__ import annotations

from custom_components.bluesight.device_index import owner_entry, restart_button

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
