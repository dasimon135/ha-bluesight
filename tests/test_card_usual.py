"""The card says when a device is away from the proxy it is usually on.

One muted line, in the rack, on the tile and in the detail. It is a fact and
not a warning, so nothing turns amber.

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

AWAY = {"source": "14:2B:2F:A0:34:4A", "name": "Atome Mesh", "key_missing": False}


def _device(name, usual, address, rssi=-60, quality="good"):
    return {
        "address": address,
        "name": name,
        "device_id": "d",
        "path": {"rssi": rssi, "quality": quality},
        "history": None,
        "usual": usual,
    }


def _states(*devices) -> dict:
    return {
        "sensor.attic_slots_used": {
            "state": str(len(devices)),
            "attributes": {
                "total": 3,
                "free": 3 - len(devices),
                "allocated_devices": list(devices),
                "friendly_name": "Proxy Attic Slots Used",
            },
        }
    }


def _run(*devices, layout=None, **scenario) -> dict:
    states = _states(*devices)
    config = {"layout": layout} if layout else {}
    out = subprocess.run(
        [NODE, str(HARNESS), json.dumps({"config": config, "states": states, **scenario})],
        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    )
    return json.loads(out.stdout)


BOX = _device("Mesh box", AWAY, "C3:EB:49:65:67:55")
HOME = _device("Madoka", None, "AA:BB:CC:DD:EE:01", rssi=-90, quality="weak")


@pytest.mark.parametrize("layout", [None, "rings"])
def test_a_device_away_names_its_usual_proxy(layout) -> None:
    assert "Usually on Atome Mesh" in _run(BOX, layout=layout)["html"]
    assert "Usually on" not in _run(HOME, layout=layout)["html"]


def test_a_missing_key_is_said() -> None:
    box = {**BOX, "usual": {**AWAY, "key_missing": True}}
    assert "Usually on Atome Mesh, which has no pairing key for it" in _run(box)["html"]


def test_the_line_speaks_french() -> None:
    assert "D'habitude sur Atome Mesh" in _run(BOX, language="fr")["html"]


def test_a_device_away_comes_before_a_weak_signal() -> None:
    html = _run(HOME, BOX, layout="rings")["html"]
    assert html.index('device-title">Mesh box') < html.index('device-title">Madoka')


def test_the_line_appears_as_soon_as_the_device_is_away() -> None:
    """Nothing else moves then: the card must not skip that redraw."""
    home = {**BOX, "usual": None}
    assert "Usually on" in _run(home, nextStates=_states(BOX))["html"]
    assert "Usually on" not in _run(BOX, nextStates=_states(home))["html"]


def test_the_detail_says_it_too() -> None:
    assert "Usually on Atome Mesh" in _run(BOX, layout="rings", tapDevice=0)["dialog"]


def test_the_line_counts_in_the_height() -> None:
    boxes = [{**BOX, "address": f"C3:EB:49:65:67:0{i}"} for i in range(3)]
    homes = [{**b, "usual": None} for b in boxes]
    assert _run(*boxes)["size"] > _run(*homes)["size"]


def test_a_backend_too_old_to_say_draws_the_rack_as_before() -> None:
    old = {k: v for k, v in BOX.items() if k != "usual"}
    html = _run(old)["html"]
    assert "Mesh box" in html
    assert "Usually on" not in html
