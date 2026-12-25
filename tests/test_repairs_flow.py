"""The fix flows behind the remedy Repairs and the pause reminder.

Driven as ``test_repairs`` drives the retirement flow: the flow object is
built by ``async_create_fix_flow`` and its steps are called directly, with
``proxy_actions`` swapped for a recorder. Whether the actions themselves act
and refuse correctly is ``test_proxy_actions``'s business.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant.components.repairs")

from custom_components.bluesight import proxy_actions
from custom_components.bluesight import repairs as module
from custom_components.bluesight.repairs import RemedyFlow, ResumeFlow, RetireProxyFlow

COMPONENT = Path(__file__).parent.parent / "custom_components" / "bluesight"
PROXY = "D0:CF:13:0F:05:5A"
DEV = "AA:BB:CC:DD:EE:01"
COORDINATOR = object()

RESTART_DATA = {
    "action": "restart_proxy", "target": PROXY, "incident_key": "k",
    "proxy": "Atome Buanderie", "devices": "2",
}
DISCONNECT_DATA = {
    "action": "disconnect_device", "target": PROXY, "address": DEV,
    "incident_key": "k", "device": "Madoka", "proxy": "Atome Buanderie",
}
PAUSE_DATA = {
    "action": "pause_owner", "target": DEV, "incident_key": "k",
    "device": "Madoka", "owner": "Madoka", "devices": "1",
}
RESUME_DATA = {"address": DEV, "owner": "Madoka"}


def _hass(loaded=True):
    entries = [SimpleNamespace(runtime_data=COORDINATOR)] if loaded else []
    return SimpleNamespace(
        config_entries=SimpleNamespace(async_loaded_entries=lambda domain: entries)
    )


@pytest.fixture
def acted(monkeypatch):
    """Every proxy_actions call the flows make, in order."""
    calls: list[tuple] = []

    def _recorder(name):
        async def _act(*args):
            calls.append((name, *args))
        return _act

    for name in (
        "async_restart_proxy", "async_disconnect_device",
        "async_pause_owner", "async_resume_owner",
    ):
        monkeypatch.setattr(proxy_actions, name, _recorder(name))
    return calls


async def _flow(issue_id, data, hass=None):
    flow = await module.async_create_fix_flow(object(), issue_id, data)
    flow.hass = hass or _hass()
    return flow


async def test_each_issue_opens_its_own_flow():
    assert isinstance(await _flow("remedy_ghost_slot_x", RESTART_DATA), RemedyFlow)
    assert isinstance(await _flow("owner_paused_entry1", RESUME_DATA), ResumeFlow)
    assert isinstance(
        await _flow(f"proxy_retired_{PROXY}", {"source": PROXY}), RetireProxyFlow
    )


async def test_the_restart_is_asked_before_it_is_run(acted):
    flow = await _flow("remedy_x", RESTART_DATA)
    shown = await flow.async_step_init()
    assert shown["type"] == "form"
    assert acted == []
    # The confirmation names what stops, and nothing internal.
    assert shown["description_placeholders"] == {"proxy": "Atome Buanderie", "devices": "2"}
    done = await flow.async_step_confirm({})
    assert done["type"] == "create_entry"
    assert acted == [("async_restart_proxy", flow.hass, COORDINATOR, PROXY, "k")]


async def test_the_disconnect_runs_on_the_proxy_and_the_device(acted):
    flow = await _flow("remedy_x", DISCONNECT_DATA)
    await flow.async_step_confirm({})
    assert acted == [
        ("async_disconnect_device", flow.hass, COORDINATOR, PROXY, DEV, "k")
    ]


async def test_the_pause_runs_against_the_incident_it_was_offered_for(acted):
    flow = await _flow("remedy_x", PAUSE_DATA)
    await flow.async_step_confirm({})
    assert acted == [("async_pause_owner", flow.hass, COORDINATOR, DEV, "k")]


async def test_resume_resumes_by_address(acted):
    flow = await _flow("owner_paused_entry1", RESUME_DATA)
    assert (await flow.async_step_init())["description_placeholders"] == RESUME_DATA
    await flow.async_step_confirm({})
    assert acted == [("async_resume_owner", flow.hass, COORDINATOR, DEV)]


async def test_a_refusal_ends_the_flow_with_its_own_reason(monkeypatch):
    async def _refuse(*args):
        raise proxy_actions.refusal("restart_cooldown", proxy="Atome", minutes=9)

    monkeypatch.setattr(proxy_actions, "async_restart_proxy", _refuse)
    flow = await _flow("remedy_x", RESTART_DATA)
    result = await flow.async_step_confirm({})
    assert result["type"] == "abort"
    assert result["reason"] == "restart_cooldown"
    assert result["description_placeholders"] == {"proxy": "Atome", "minutes": "9"}


async def test_an_action_this_version_does_not_know_is_not_run(acted):
    flow = await _flow("remedy_x", {**RESTART_DATA, "action": "unpair"})
    result = await flow.async_step_confirm({})
    assert result["reason"] == "incident_resolved"
    assert acted == []


@pytest.mark.parametrize(
    ("issue_id", "data", "reason"),
    [
        ("remedy_x", RESTART_DATA, "incident_resolved"),
        ("owner_paused_entry1", RESUME_DATA, "owner_not_paused"),
    ],
)
async def test_with_bluesight_unloaded_nothing_is_run(acted, issue_id, data, reason):
    flow = await _flow(issue_id, data, _hass(loaded=False))
    result = await flow.async_step_confirm({})
    assert result["reason"] == reason
    assert acted == []


@pytest.mark.parametrize("catalogue", ["strings.json", "translations/fr.json"])
def test_every_refusal_has_a_message_and_an_abort_string(catalogue):
    """A refusal key with no string shows the user a bare key: in the action's
    error, or in the Repair the refusal aborts."""
    source = (COMPONENT / "proxy_actions.py").read_text(encoding="utf-8")
    source += (COMPONENT / "repairs.py").read_text(encoding="utf-8")
    keys = set(re.findall(r'refusal\(\s*"(\w+)"', source))
    keys |= set(re.findall(r'_unavailable = "(\w+)"', source))
    assert keys  # the pattern still finds them
    strings = json.loads((COMPONENT / catalogue).read_text(encoding="utf-8"))
    assert keys <= set(strings["exceptions"])
    for issue in (
        "remedy_restart_proxy", "remedy_disconnect_device",
        "remedy_pause_owner", "owner_paused",
    ):
        assert keys <= set(strings["issues"][issue]["fix_flow"]["abort"])
