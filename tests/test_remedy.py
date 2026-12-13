"""Which action fixes which incident, decided once for every surface.

The Repair, the card, the event and the phone blueprint all ask this function;
none of them decides on its own, so they cannot disagree.
"""
from __future__ import annotations

import pytest

from custom_components.bluesight.incident_policy import Remedy, remedy_for
from custom_components.bluesight.model import Incident, IncidentKind

DEV = "aa:bb:cc:dd:ee:01"
P1 = "D0:CF:13:0F:05:5A"
P2 = "D0:CF:13:0E:C9:2A"


def test_a_ghost_slot_restarts_the_proxy_holding_it():
    inc = Incident(IncidentKind.GHOST_SLOT, DEV, [P1])
    assert remedy_for(inc) == Remedy("restart_proxy", P1)


def test_a_deadlock_restarts_one_of_its_proxies_always_the_same_one():
    a = Incident(IncidentKind.DEADLOCK, DEV, [P2, P1])
    b = Incident(IncidentKind.DEADLOCK, DEV, [P1, P2])
    assert remedy_for(a) == remedy_for(b) == Remedy("restart_proxy", P2)


def test_a_stalled_proxy_restarts_itself():
    inc = Incident(IncidentKind.PROXY_STALLED, P1.lower(), [P1])
    assert remedy_for(inc) == Remedy("restart_proxy", P1)


def test_a_storm_pauses_the_owner_and_never_reloads_it():
    inc = Incident(IncidentKind.STORM, DEV, [])
    assert remedy_for(inc) == Remedy("pause_owner", DEV.upper())


@pytest.mark.parametrize(
    "kind",
    [IncidentKind.BOND_LOST, IncidentKind.PROXY_OFFLINE, IncidentKind.PROXY_REBOOT_STORM],
)
def test_kinds_with_no_safe_action_get_none(kind):
    assert remedy_for(Incident(kind, DEV, [P1])) is None


def test_a_slot_incident_naming_no_proxy_gets_none():
    assert remedy_for(Incident(IncidentKind.GHOST_SLOT, DEV, [])) is None


def test_every_kind_is_decided():
    """A new kind must be added here on purpose, not fall through by accident."""
    for kind in IncidentKind:
        remedy_for(Incident(kind, DEV, [P1]))  # must not raise
