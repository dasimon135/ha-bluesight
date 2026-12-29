"""The "Pairing keys" section, last in every card but the one-line one.

They run the shipped card under Node (``tests/card_harness.js``) and are
skipped when Node is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
HARNESS = Path(__file__).with_name("card_harness.js")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

ASK = {"type": "bluesight/pairing_keys"}
STATES = {
    "sensor.attic_slots_used": {
        "state": "0",
        "attributes": {"total": 3, "free": 3, "allocated_devices": []},
    }
}
GRID = {
    "proxies": [
        {"source": "P1", "name": "Proxy Attic", "reported": True},
        {"source": "P2", "name": "Proxy Cellar", "reported": True},
        {"source": "P3", "name": "Proxy Shed", "reported": False},
    ],
    "devices": [
        {"address": "A1", "name": "Madoka attic", "known": True,
         "keys": ["P1"], "held": ["P1"]},
        {"address": "A2", "name": "", "known": False, "keys": ["P1", "P2"], "held": []},
    ],
}


def _run(grid=GRID, *, config=None, **scenario) -> dict:
    payload = {
        "config": config or {"layout": "tile"},
        "states": STATES,
        "tap": True,
        "wsByType": {"bluesight/pairing_keys": grid},
        **scenario,
    }
    out = subprocess.run(
        [NODE, str(HARNESS), json.dumps(payload)],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    )
    return json.loads(out.stdout)


def _open(grid=GRID, **scenario) -> str:
    return _run(grid, keysToggle=1, **scenario)["dialog"]


def test_the_popup_shows_the_section_folded() -> None:
    result = _run()
    assert "Pairing keys" in result["dialog"]
    assert "keys-grid" not in result["dialog"]
    assert result["attrs"]["keys-toggle"]["aria-expanded"] == "false"


def test_a_click_unfolds_it_and_another_folds_it() -> None:
    assert "keys-grid" in _open()
    assert "keys-grid" not in _run(keysToggle=2)["dialog"]


def test_it_is_in_the_rings_popup_too() -> None:
    assert "keys-grid" in _open(config={"layout": "tile", "popup_layout": "rings"})


@pytest.mark.parametrize("layout", ["full", "rings"])
def test_a_card_on_the_dashboard_shows_it_folded_then_unfolds(layout) -> None:
    folded = _run(config={"layout": layout}, tap=False)
    assert folded["ws"] == [ASK]
    assert "Pairing keys" in folded["html"]
    assert "keys-grid" not in folded["html"]
    opened = _run(config={"layout": layout}, tap=False, keysToggle=1)
    assert "keys-grid" in opened["html"]
    assert opened["size"] > folded["size"]


SILENT = {
    "proxies": [{"source": "P1", "name": "Proxy Attic", "reported": False}],
    "devices": [],
}


def _later(first, after_ms) -> dict:
    """A dashboard card whose first answer was ``first``, updated later on."""
    moved = json.loads(json.dumps(STATES))
    moved["sensor.attic_slots_used"]["state"] = "1"
    return _run(
        first, config={"layout": "rings"}, tap=False, lateStates=moved,
        lateAfter=after_ms, lateWs={"bluesight/pairing_keys": GRID},
    )


def test_a_folded_card_asks_again_until_a_proxy_reports() -> None:
    """A dashboard left open over a restart, before the proxies are back."""
    result = _later(SILENT, 61_000)
    assert result["ws"] == [ASK, ASK]
    assert "Pairing keys" in result["html"]


def test_it_does_not_ask_again_within_the_minute() -> None:
    assert _later(SILENT, 5_000)["ws"] == [ASK]


def test_a_folded_card_with_its_answer_stops_asking() -> None:
    assert _later(GRID, 61_000)["ws"] == [ASK]


def test_the_one_line_card_asks_nothing_until_tapped() -> None:
    assert _run(tap=False)["ws"] == []
    assert _run()["ws"] == [ASK]


def test_unfolding_asks_again() -> None:
    assert _run(keysToggle=1)["ws"] == [ASK, ASK]


def test_every_cell_carries_one_of_three_states() -> None:
    dialog = _open()
    # The legend repeats each state once, outside the grid.
    grid = dialog.split("keys-grid")[1].split("</table>")[0]
    assert grid.count("keys-cell has") == 3
    assert grid.count("keys-cell none") == 1
    assert grid.count("keys-cell unreported") == 2


def test_the_connection_is_marked_on_the_proxy_holding_it() -> None:
    grid = _open().split("keys-grid")[1].split("</table>")[0]
    assert grid.count(" held") == 1
    assert "keys-cell has held" in grid


def test_a_cell_says_its_state_in_words() -> None:
    attrs = _run(keysToggle=1)["attrs"]
    assert attrs["keys-cell has held"]["aria-label"] == "pairing key, connected now"
    assert attrs["keys-cell none"]["aria-label"] == "no key"
    assert attrs["keys-cell unreported"]["aria-label"] == "not reported"


def test_an_unknown_device_shows_its_address_and_says_so() -> None:
    dialog = _open()
    assert "A2" in dialog
    assert dialog.count("unknown to Home Assistant") == 1


def test_without_a_proxy_reporting_there_is_no_section() -> None:
    assert "Pairing keys" not in _run(SILENT)["dialog"]


def test_a_backend_without_the_command_draws_nothing() -> None:
    assert "Pairing keys" not in _run(wsError=True)["dialog"]
    assert "Pairing keys" not in _run(noWS=True)["dialog"]


def test_proxies_that_hold_no_key_say_so() -> None:
    assert "No proxy holds a pairing key." in _open({**GRID, "devices": []})


def test_it_speaks_french() -> None:
    dialog = _open(language="fr")
    assert "Clés d'appairage" in dialog
    assert "Pairing keys" not in dialog


def test_an_update_while_unfolded_asks_again_and_keeps_the_grid() -> None:
    moved = json.loads(json.dumps(STATES))
    moved["sensor.attic_slots_used"]["state"] = "1"
    result = _run(keysToggle=1, lateStates=moved)
    assert result["ws"] == [ASK, ASK, ASK]
    assert "keys-grid" in result["dialog"]
