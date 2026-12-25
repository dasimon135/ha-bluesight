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


# --- where the proxy can close one connection -------------------------------


def test_a_ghost_slot_is_disconnected_where_the_proxy_can():
    asked = []

    def can(source, address):
        asked.append((source, address))
        return True

    inc = Incident(IncidentKind.GHOST_SLOT, DEV, [P1.lower()])
    assert remedy_for(inc, can) == Remedy("disconnect_device", P1, DEV.upper())
    assert asked == [(P1, DEV.upper())]


def test_a_deadlock_is_disconnected_on_whichever_proxy_can():
    """Freeing either side ends the duplicate, so the one that can do it
    without a restart is preferred over the first in order."""
    inc = Incident(IncidentKind.DEADLOCK, DEV, [P1, P2])
    assert remedy_for(inc, lambda s, a: True).target == P2
    assert remedy_for(inc, lambda s, a: s == P1) == Remedy(
        "disconnect_device", P1, DEV.upper()
    )
    assert remedy_for(inc, lambda s, a: False) == Remedy("restart_proxy", P2)


@pytest.mark.parametrize(
    "kind", [k for k in IncidentKind if k not in (IncidentKind.GHOST_SLOT, IncidentKind.DEADLOCK)]
)
def test_no_other_kind_is_ever_answered_with_a_disconnect(kind):
    """A storm above all: the owner reconnects at once and tries again."""
    inc = Incident(kind, DEV, [P1])
    assert remedy_for(inc, lambda s, a: True) == remedy_for(inc)
