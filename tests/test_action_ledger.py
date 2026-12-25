"""What BlueSight did, so its detectors do not read it back as a fault."""
from __future__ import annotations

from custom_components.bluesight.action_ledger import (
    DISCONNECT_TRIED_S,
    EXPECTED_REBOOT_S,
    RELOAD_QUIET_S,
    RESTART_COOLDOWN_S,
    ActionLedger,
)

P = "D0:CF:13:0F:05:5A"
DEV = "AA:BB:CC:DD:EE:01"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_restart_makes_the_next_reboot_expected_for_five_minutes():
    clock = Clock()
    ledger = ActionLedger(clock)
    assert not ledger.reboot_expected(P)
    ledger.record_restart(P.lower())
    assert ledger.reboot_expected(P)
    clock.now += EXPECTED_REBOOT_S + 1
    assert not ledger.reboot_expected(P)


def test_a_second_restart_inside_the_cooldown_is_refused_with_the_first_time():
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_restart(P)
    clock.now += 60
    assert ledger.restart_blocked_since(P) == 1000.0
    clock.now = 1000.0 + RESTART_COOLDOWN_S + 1
    assert ledger.restart_blocked_since(P) is None


def test_a_reload_quiets_the_address_for_two_minutes():
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_reload(DEV.lower())
    assert ledger.quiet_addresses() == {DEV}
    clock.now += RELOAD_QUIET_S + 1
    assert ledger.quiet_addresses() == set()


def test_a_paused_entry_quiets_all_its_addresses_until_resumed():
    ledger = ActionLedger(Clock())
    ledger.pause("entry1", [DEV, "AA:BB:CC:DD:EE:02"])
    assert ledger.entry_paused("entry1")
    assert ledger.quiet_addresses() == {DEV, "AA:BB:CC:DD:EE:02"}
    assert ledger.resume("entry1") == [DEV, "AA:BB:CC:DD:EE:02"]
    assert not ledger.entry_paused("entry1")
    assert ledger.quiet_addresses() == set()


def test_resuming_an_entry_that_is_not_paused_returns_none():
    assert ActionLedger(Clock()).resume("nope") is None


def test_the_cooldown_says_how_long_is_left():
    clock = Clock()
    ledger = ActionLedger(clock)
    assert ledger.restart_cooldown_left(P) is None
    ledger.record_restart(P)
    clock.now += 60
    assert ledger.restart_cooldown_left(P) == RESTART_COOLDOWN_S - 60
    clock.now += RESTART_COOLDOWN_S
    assert ledger.restart_cooldown_left(P) is None


def test_a_reload_stays_quiet_through_a_slow_thermostat_reconnect():
    """Measured on real hardware: a reloaded Daikin BRC1H took 2 min 10 s to
    reconnect, failing attempts all the while. Those failures are the reload's
    doing and must not reach the storm window."""
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_reload(DEV)
    clock.now += 130
    assert DEV in ledger.quiet_addresses()


def test_a_disconnect_quiets_the_device_as_a_reload_does():
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_disconnect(P.lower(), DEV.lower())
    assert ledger.quiet_addresses() == {DEV}
    clock.now += RELOAD_QUIET_S + 1
    assert ledger.quiet_addresses() == set()


def test_a_disconnect_is_remembered_past_the_quiet_and_only_for_its_slot():
    """A slot it did not free is judged again only once the quiet is over, and
    must then still read as tried."""
    clock = Clock()
    ledger = ActionLedger(clock)
    ledger.record_disconnect(P, DEV)
    clock.now += RELOAD_QUIET_S + 1
    assert ledger.disconnect_tried(P.lower(), DEV.lower())
    assert not ledger.disconnect_tried("D0:CF:13:0E:C9:2A", DEV)
    assert not ledger.disconnect_tried(P, "AA:BB:CC:DD:EE:02")
    clock.now = 1000.0 + DISCONNECT_TRIED_S + 1
    assert not ledger.disconnect_tried(P, DEV)


def test_a_disconnect_that_never_left_is_taken_back():
    ledger = ActionLedger(Clock())
    ledger.record_disconnect(P, DEV)
    ledger.forget_disconnect(P, DEV)
    assert not ledger.disconnect_tried(P, DEV)
    assert ledger.quiet_addresses() == set()
