"""Restart, reload, pause and resume from a detail of the card.

The detail asks ``bluesight/actions`` what it may offer and calls the matching
``bluesight.*`` action on a second click. Only for an admin: the actions are
registered admin-only, so a button shown to anyone else could only fail.

They run the shipped card under Node (``tests/card_harness.js``) and are
skipped when Node is not installed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
HARNESS = Path(__file__).with_name("card_harness.js")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

SOURCE = "D0:CF:13:0F:05:5A"
DEVICE = "AA:BB:CC:DD:EE:01"
ADMIN = {"is_admin": True}

STATES = {
    "sensor.attic_slots_used": {
        "state": "1",
        "attributes": {
            "total": 3,
            "free": 2,
            "source": SOURCE,
            "allocated_devices": [
                {
                    "address": DEVICE,
                    "name": "Madoka attic",
                    "device_id": "d1",
                    "path": {"rssi": -60, "quality": "good"},
                }
            ],
            "friendly_name": "Proxy Attic Slots Used",
        },
    }
}

PROXY_OFFERS = {"restart": True, "reason": "", "devices": 1, "admin": True}
DEVICE_OFFERS = {"owner": "Madoka", "paused": False, "devices": 1, "reason": "", "admin": True}


def _run(**scenario) -> dict:
    out = subprocess.run(
        [NODE, str(HARNESS), json.dumps({"states": STATES, **scenario})],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=30,
    )
    return json.loads(out.stdout)


def _proxy(offers=PROXY_OFFERS, user=ADMIN, **scenario) -> dict:
    return _run(
        config={"layout": "rings", "show_devices": False},
        tapRing=0,
        user=user,
        wsByType={"bluesight/proxy_timeline": {}, "bluesight/actions": offers},
        **scenario,
    )


def _device(offers=DEVICE_OFFERS, user=ADMIN, **scenario) -> dict:
    return _run(
        config={"layout": "rings"},
        tapDevice=0,
        user=user,
        wsByType={"bluesight/device_timeline": {}, "bluesight/actions": offers},
        **scenario,
    )


def _buttons(result: dict) -> list[str]:
    return re.findall(r'<button class="detail-action">([^<]*)</button>', result["dialog"])


# --- what is offered ----------------------------------------------------------


def test_a_proxy_detail_asks_what_it_may_offer_by_source() -> None:
    result = _proxy()
    assert {"type": "bluesight/actions", "source": SOURCE} in result["ws"]
    assert _buttons(result) == ["Restart proxy"]


def test_a_device_detail_asks_by_address_and_offers_reload_and_pause() -> None:
    result = _device()
    assert {"type": "bluesight/actions", "address": DEVICE} in result["ws"]
    assert _buttons(result) == ["Reload", "Pause"]


def test_a_paused_device_offers_only_resume() -> None:
    assert _buttons(_device({**DEVICE_OFFERS, "paused": True})) == ["Resume"]


def test_nothing_to_offer_draws_no_row() -> None:
    for result in (
        _proxy({**PROXY_OFFERS, "restart": False, "reason": "no_restart_button"}),
        _device({**DEVICE_OFFERS, "owner": "", "reason": "owner_unknown"}),
    ):
        assert "detail-actions" not in result["dialog"]


def test_the_backend_saying_not_admin_draws_no_row() -> None:
    assert "detail-actions" not in _proxy({**PROXY_OFFERS, "admin": False})["dialog"]


def test_a_user_who_is_not_admin_is_not_even_asked() -> None:
    """The actions are admin-only; asking on anyone else's behalf is a
    round trip whose only possible answer is no."""
    for result in (_proxy(user={"is_admin": False}), _proxy(user=None)):
        assert not any(m["type"] == "bluesight/actions" for m in result["ws"])
        assert "detail-actions" not in result["dialog"]


def test_a_failed_question_draws_no_row() -> None:
    assert "detail-actions" not in _proxy(wsError=True)["dialog"]


# --- two clicks -------------------------------------------------------------


def test_one_click_only_asks_for_confirmation() -> None:
    result = _proxy(actionClick=0)
    assert result["services"] == []
    assert _buttons(result) == ["Confirm?"]


def test_the_second_click_restarts_the_proxy() -> None:
    result = _proxy(actionClick=0, actionConfirm=True)
    assert result["services"] == [
        {"domain": "bluesight", "service": "restart_proxy", "data": {"source": SOURCE}}
    ]
    assert "Done." in result["dialog"]


def test_the_second_click_pauses_the_device_owner() -> None:
    result = _device(actionClick=1, actionConfirm=True)
    assert result["services"] == [
        {"domain": "bluesight", "service": "pause_owner", "data": {"address": DEVICE}}
    ]


def test_a_refusal_shows_home_assistants_own_message() -> None:
    message = "BlueSight restarted Proxy Attic less than 10 minutes ago. Try again in 9 min."
    result = _proxy(actionClick=0, actionConfirm=True, serviceError=message)
    assert message in result["dialog"]
    assert "Done." not in result["dialog"]


def test_the_buttons_speak_french() -> None:
    result = _device(language="fr")
    assert _buttons(result) == ["Recharger", "Mettre en pause"]


# --- closing one connection ---------------------------------------------------

HELD = {**DEVICE_OFFERS, "disconnect": [{"source": SOURCE, "proxy": "Atome Attic"}]}


def test_a_device_on_a_capable_proxy_can_be_disconnected_from_it() -> None:
    assert _buttons(_device(HELD)) == ["Disconnect from Atome Attic", "Reload", "Pause"]


def test_a_device_nobody_owns_can_still_be_disconnected() -> None:
    offers = {**HELD, "owner": "", "reason": "owner_unknown"}
    assert _buttons(_device(offers)) == ["Disconnect from Atome Attic"]


def test_disconnect_takes_two_clicks_and_names_the_proxy_and_the_device() -> None:
    armed = _device(HELD, actionClick=0)
    assert armed["services"] == []
    assert _buttons(armed)[0] == "Confirm?"
    result = _device(HELD, actionClick=0, actionConfirm=True)
    assert result["services"] == [
        {
            "domain": "bluesight",
            "service": "disconnect_device",
            "data": {"address": DEVICE, "source": SOURCE},
        }
    ]


def test_disconnect_speaks_french() -> None:
    assert _buttons(_device(HELD, language="fr"))[0] == "Déconnecter de Atome Attic"


# --- sending a device back ----------------------------------------------------

AWAY = {
    **DEVICE_OFFERS,
    "disconnect": [
        {"source": SOURCE, "proxy": "Atome Attic", "send_back": "Atome Mesh"}
    ],
}
HINT = "Home Assistant then chooses the proxy"


def test_send_back_replaces_disconnect_and_promises_nothing() -> None:
    result = _device(AWAY)
    assert _buttons(result) == ["Send back to Atome Mesh", "Reload", "Pause"]
    assert HINT in result["dialog"]
    assert HINT not in _device(HELD)["dialog"]


def test_send_back_closes_the_connection_on_the_proxy_holding_it() -> None:
    result = _device(AWAY, actionClick=0, actionConfirm=True)
    assert result["services"] == [
        {
            "domain": "bluesight",
            "service": "disconnect_device",
            "data": {"address": DEVICE, "source": SOURCE},
        }
    ]


def test_send_back_speaks_french() -> None:
    assert _buttons(_device(AWAY, language="fr"))[0] == "Renvoyer vers Atome Mesh"


# --- what BlueSight paused ----------------------------------------------------
#
# A paused device holds no slot, so it has no tile to open a detail from. The
# incident sensor's `paused` attribute is where the card finds it instead.

PAUSED = [{"owner": "Madoka Manon", "address": "9C:AC:6D:D4:F9:FC", "devices": 1}]


def _paused_states(paused=PAUSED) -> dict:
    return {
        **STATES,
        "binary_sensor.bluesight_incident": {
            "state": "off",
            "attributes": {"incident_count": 0, "incidents": [], "paused": paused},
        },
    }


def _card(user=ADMIN, paused=PAUSED, **scenario) -> dict:
    return _run(
        config={"layout": "rings", "show_devices": False},
        states=_paused_states(paused),
        user=user,
        **scenario,
    )


def test_an_admin_sees_what_bluesight_paused_with_resume() -> None:
    result = _card()
    assert "Paused by BlueSight" in result["html"]
    assert "Madoka Manon" in result["html"]
    assert re.findall(r'<button class="detail-action">([^<]*)</button>', result["html"]) == [
        "Resume"
    ]


def test_nothing_paused_draws_no_block() -> None:
    assert "Paused by BlueSight" not in _card(paused=[])["html"]


def test_someone_who_is_not_admin_sees_no_block() -> None:
    """They could not resume it: the action is admin-only."""
    assert "Paused by BlueSight" not in _card(user={"is_admin": False})["html"]


def test_resume_takes_two_clicks_and_names_the_address() -> None:
    assert _card(actionClick=0)["services"] == []
    result = _card(actionClick=0, actionConfirm=True)
    assert result["services"] == [
        {
            "domain": "bluesight",
            "service": "resume_owner",
            "data": {"address": "9C:AC:6D:D4:F9:FC"},
        }
    ]


def test_the_paused_block_speaks_french() -> None:
    result = _card(language="fr")
    assert "En pause par BlueSight" in result["html"]
    assert "Relancer" in result["html"]
