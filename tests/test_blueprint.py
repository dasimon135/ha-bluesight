"""The phone blueprint: what it listens to, and what a tap can do.

Loaded with Home Assistant's own YAML loader (it understands ``!input``) and
validated by Home Assistant's own schemas: the blueprint's metadata, then,
with the inputs substituted, its triggers, conditions and actions, and the
Companion app's notify action. Whether a phone shows the button is checked on
real hardware, before a release.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("homeassistant.components.blueprint")

from custom_components.bluesight.incident_policy import remedy_for
from custom_components.bluesight.model import Incident, IncidentKind
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.util.yaml import load_yaml

PATH = (
    Path(__file__).parent.parent
    / "blueprints" / "automation" / "bluesight" / "incident_actionable.yaml"
)


@pytest.fixture(scope="module")
def blueprint() -> Blueprint:
    return Blueprint(
        load_yaml(str(PATH)), expected_domain="automation", schema=BLUEPRINT_SCHEMA
    )


@pytest.fixture(scope="module")
def automation(blueprint) -> dict:
    """The automation a user gets, defaults taken."""
    return BlueprintInputs(
        blueprint,
        {"use_blueprint": {"path": "x", "input": {"notify_device": "phone"}}},
    ).async_substitute()


def _walk(node):
    """Every mapping in the tree, depth first."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _notify(automation) -> dict:
    """The phone notification, wherever it sits in the actions."""
    (notify,) = [n for n in _walk(automation["actions"]) if n.get("domain") == "mobile_app"]
    return notify


def test_it_listens_to_new_incidents_only(automation) -> None:
    """`initial: false`: an incident already open when Home Assistant starts
    is not a new one, and would otherwise reach the phone on every restart."""
    (trigger,) = automation["triggers"]
    assert trigger["trigger"] == "event"
    assert trigger["event_type"] == "bluesight_incident"
    assert trigger["event_data"] == {"action": "opened", "initial": False}


def test_the_default_kinds_are_exactly_those_with_a_remedy(blueprint) -> None:
    with_remedy = {
        kind.value
        for kind in IncidentKind
        if remedy_for(Incident(kind, "AA:BB:CC:DD:EE:01", ["D0:CF:13:0F:05:5A"]))
    }
    assert set(blueprint.inputs["kinds"]["default"]) == with_remedy
    offered = {o["value"] for o in blueprint.inputs["kinds"]["selector"]["select"]["options"]}
    assert offered == {kind.value for kind in IncidentKind}


def test_it_only_ever_restarts_a_proxy_or_closes_one_connection(automation) -> None:
    """A pause can stop devices nobody asked about, and a phone has no second
    confirmation: it goes to the Repair, never through this blueprint."""
    called = {
        node["action"]
        for node in _walk(automation["actions"])
        if isinstance(node.get("action"), str) and "." in node["action"]
    }
    assert called == {"bluesight.restart_proxy", "bluesight.disconnect_device"}
    assert "pause_owner" not in PATH.read_text(encoding="utf-8").replace(
        "remedy == 'pause_owner'", ""
    )


def test_the_restart_names_the_incident_so_a_late_tap_does_nothing(automation) -> None:
    (restart,) = [
        n for n in _walk(automation["actions"]) if n.get("action") == "bluesight.restart_proxy"
    ]
    assert restart["data"] == {
        "source": "{{ trigger.event.data.remedy_target }}",
        "incident_key": "{{ trigger.event.data.key }}",
    }


def test_the_disconnect_names_the_proxy_the_device_and_the_incident(automation) -> None:
    (disconnect,) = [
        n for n in _walk(automation["actions"])
        if n.get("action") == "bluesight.disconnect_device"
    ]
    assert disconnect["data"] == {
        "source": "{{ trigger.event.data.remedy_target }}",
        "address": "{{ trigger.event.data.address }}",
        "incident_key": "{{ trigger.event.data.key }}",
    }


def test_the_pause_button_opens_the_repairs(automation) -> None:
    assert "'uri': '/config/repairs'" in automation["variables"]["notification_actions"]


def test_the_notification_uses_only_what_the_companion_app_accepts(automation) -> None:
    """The fields of `mobile_app`'s notify device action (its `ACTION_SCHEMA`,
    read in Home Assistant 2026.7). That module cannot be imported here: it
    pulls in `camera`, whose `turbojpeg` the test requirements do not carry.
    `data` is a complex template, so the button list may be one."""
    notify = _notify(automation)
    assert (notify["domain"], notify["type"]) == ("mobile_app", "notify")
    assert set(notify) <= {"domain", "type", "device_id", "message", "title", "data"}
    assert notify["device_id"] == "phone"


# --- the hold-off -------------------------------------------------------------
#
# A ghost slot can open and close within seconds (a mesh link on real hardware
# did it several times an hour). A phone button for an incident already gone
# teaches people to ignore the button, so the blueprint waits first.


def test_the_hold_off_defaults_to_two_minutes_and_can_be_turned_off(blueprint) -> None:
    hold = blueprint.inputs["hold_off"]
    assert hold["default"] == 120
    assert hold["selector"]["number"]["min"] == 0


def test_an_incident_resolved_within_the_hold_off_sends_nothing(automation) -> None:
    """Before the notification, wait for this very incident to resolve; if it
    does, stop. The wait is keyed on the incident, so another incident
    resolving does not cancel this one."""
    assert automation["variables"]["incident_key"] == "{{ trigger.event.data.key }}"
    hold_off = automation["actions"][0]
    (wait,) = [n for n in _walk(hold_off) if "wait_for_trigger" in n]
    (trigger,) = wait["wait_for_trigger"]
    assert trigger["event_type"] == "bluesight_incident"
    assert trigger["event_data"] == {"action": "resolved", "key": "{{ incident_key }}"}
    assert wait["continue_on_timeout"] is True
    assert any("stop" in n for n in _walk(hold_off))
    # And the notification comes after it, never before.
    assert _notify(automation) not in list(_walk(hold_off))
