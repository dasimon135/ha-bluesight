"""Home Assistant accepts the phone blueprint as a user would get it.

Template validation needs a running Home Assistant, so this needs the ``hass``
fixture and runs on CI/Linux only (see ``test_config_flow``). The structure is
tested in ``test_blueprint``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component.plugins")

from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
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
    # The nested wait is a trigger of its own, validated as one.
    wait = automation["actions"][1]["then"][0]["wait_for_trigger"]
    await async_validate_trigger_config(hass, cv.TRIGGER_SCHEMA(wait))
