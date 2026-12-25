"""Home Assistant accepts the phone blueprint as a user would get it.

Template validation needs a running Home Assistant, so this needs the ``hass``
fixture and runs on CI/Linux only (see ``test_config_flow``). The structure is
tested in ``test_blueprint``.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component.plugins")

from pytest_homeassistant_custom_component.common import async_mock_service

from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.trigger import async_validate_trigger_config
from homeassistant.util.yaml import load_yaml

PATH = (
    Path(__file__).parent.parent
    / "blueprints" / "automation" / "bluesight" / "incident_actionable.yaml"
)


async def test_home_assistant_accepts_what_the_user_gets(hass: HomeAssistant) -> None:
    blueprint = Blueprint(
        load_yaml(str(PATH)), expected_domain="automation", schema=BLUEPRINT_SCHEMA
    )
    automation = BlueprintInputs(
        blueprint,
        {"use_blueprint": {"path": "x", "input": {"notify_device": "phone"}}},
    ).async_substitute()
    await async_validate_trigger_config(hass, cv.TRIGGER_SCHEMA(automation["triggers"]))
    cv.CONDITIONS_SCHEMA(automation["conditions"])
    cv.SCRIPT_SCHEMA(automation["actions"])
    # Each nested wait is a trigger of its own, validated as one.
    waits = [n["wait_for_trigger"] for n in _walk(automation["actions"]) if "wait_for_trigger" in n]
    assert len(waits) == 2  # the hold-off, then the button
    for wait in waits:
        await async_validate_trigger_config(hass, cv.TRIGGER_SCHEMA(wait))


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


# --- the hold-off, run ---------------------------------------------------------
#
# The blueprint's own actions run by Home Assistant's script engine. Only the
# phone notification is swapped for a recording service: a Companion app device
# cannot exist in a test, and what is asserted is whether it would be sent.
#
# Validated as Home Assistant validates an automation, not just by
# `cv.SCRIPT_SCHEMA`: that one checks the structure only, and leaves a nested
# event trigger's `event_type` a bare string where its own schema makes it a
# list, so the wait never hears anything and every case reads as a timeout.


async def _run_actions(hass: HomeAssistant, fire=None, hold_off=1):
    blueprint = Blueprint(
        load_yaml(str(PATH)), expected_domain="automation", schema=BLUEPRINT_SCHEMA
    )
    actions = BlueprintInputs(
        blueprint,
        {"use_blueprint": {"path": "x", "input": {"notify_device": "phone"}}},
    ).async_substitute()["actions"]
    actions = [
        {"action": "test.notify"} if a.get("domain") == "mobile_app" else a
        for a in actions
    ]
    sent = async_mock_service(hass, "test", "notify")
    validated = await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(actions))
    script = Script(hass, validated, "hold-off", "automation")
    run_variables = {
        "trigger": {"event": {"data": {"key": "ghost_slot:K", "remedy": ""}}},
        "hold_off": hold_off,
        "incident_key": "ghost_slot:K",
        "remedy": "",
        "notification_actions": [],
        "action_id": "BLUESIGHT_K",
    }
    run = asyncio.ensure_future(script.async_run(run_variables, Context()))
    # Fired again and again until the run ends: an event fired before the wait
    # has attached is simply missed, which would test the timing and not the
    # blueprint. A key that does not match is never heard however often.
    loop = asyncio.get_running_loop()
    started = loop.time()
    while fire is not None and not run.done() and loop.time() - started < 5:
        hass.bus.async_fire("bluesight_incident", fire)
        await asyncio.sleep(0.1)
    await asyncio.wait_for(run, 10)
    return sent


async def test_an_incident_resolved_during_the_hold_off_sends_nothing(
    hass: HomeAssistant,
) -> None:
    sent = await _run_actions(
        hass, {"action": "resolved", "key": "ghost_slot:K"}, hold_off=30
    )
    assert sent == []


async def test_an_incident_still_open_after_the_hold_off_is_sent(
    hass: HomeAssistant,
) -> None:
    assert len(await _run_actions(hass, hold_off=1)) == 1


async def test_another_incident_resolving_does_not_cancel_this_one(
    hass: HomeAssistant,
) -> None:
    sent = await _run_actions(
        hass, {"action": "resolved", "key": "ghost_slot:OTHER"}, hold_off=1
    )
    assert len(sent) == 1


async def test_a_zero_hold_off_sends_at_once(hass: HomeAssistant) -> None:
    assert len(await _run_actions(hass, hold_off=0)) == 1


# --- the button, tapped -------------------------------------------------------


@pytest.mark.parametrize("remedy", ["restart_proxy", "disconnect_device"])
async def test_a_tap_runs_the_remedy_the_incident_came_with(
    hass: HomeAssistant, remedy
) -> None:
    calls = {
        name: async_mock_service(hass, "bluesight", name)
        for name in ("restart_proxy", "disconnect_device")
    }
    blueprint = Blueprint(
        load_yaml(str(PATH)), expected_domain="automation", schema=BLUEPRINT_SCHEMA
    )
    actions = BlueprintInputs(
        blueprint,
        {"use_blueprint": {"path": "x", "input": {"notify_device": "phone"}}},
    ).async_substitute()["actions"]
    actions = [a for a in actions if a.get("domain") != "mobile_app"]
    validated = await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(actions))
    script = Script(hass, validated, "tap", "automation")
    data = {"key": "ghost_slot:K", "address": "DEV", "remedy": remedy, "remedy_target": "PROXY"}
    run = asyncio.ensure_future(
        script.async_run(
            {
                "trigger": {"event": {"data": data}}, "hold_off": 0,
                "incident_key": "ghost_slot:K", "remedy": remedy, "action_id": "BLUESIGHT_K",
            },
            Context(),
        )
    )
    for _ in range(50):
        if run.done():
            break
        hass.bus.async_fire("mobile_app_notification_action", {"action": "BLUESIGHT_K"})
        await asyncio.sleep(0.1)
    await asyncio.wait_for(run, 10)
    expected = {"source": "PROXY", "incident_key": "ghost_slot:K"}
    if remedy == "disconnect_device":
        expected["address"] = "DEV"
    assert {n: [c.data for c in cs] for n, cs in calls.items()} == {
        "restart_proxy": [], "disconnect_device": [], remedy: [expected],
    }
