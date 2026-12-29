"""Which proxy holds a pairing key for which device, as the card's grid reads it."""

from __future__ import annotations

import json
from types import SimpleNamespace

from custom_components.bluesight import api
from custom_components.bluesight.coordinator import BlueSightCoordinator
from custom_components.bluesight.coordinator_data import BlueSightData
from custom_components.bluesight.model import ProxyHealth, ProxySlots
from custom_components.bluesight.pairing_keys import pairing_keys
from custom_components.bluesight.telemetry import ProxyTelemetry

P1 = "D0:CF:13:0F:05:5A"
P2 = "D0:CF:13:0E:D1:9E"
P3 = "14:2B:2F:A0:34:4A"
DEV_A = "F0:B3:1E:87:AF:FE"
DEV_B = "1C:54:9E:90:E3:0E"


def _health(source, *, connectable=True, online=True, name="raw"):
    return ProxyHealth(source, name, connectable, online, 1.0, 3)


def _data(**overrides) -> BlueSightData:
    fields = {
        "proxies": [ProxySlots(P1, "raw", 3, 2, [DEV_A.lower()])],
        "proxies_health": [_health(P1), _health(P2)],
        "telemetry": [
            ProxyTelemetry(P1, bonds={DEV_A, DEV_B}),
            ProxyTelemetry(P2, bonds={DEV_A}),
        ],
        "device_names": {DEV_A: "Madoka attic", DEV_B: "Madoka cellar"},
        "proxy_display_names": {P1: "Proxy Laundry", P2: "Proxy Attic"},
    }
    return BlueSightData(**{**fields, **overrides})


def _device(grid, address):
    return next(d for d in grid["devices"] if d["address"] == address)


def test_each_device_lists_the_proxies_holding_its_key() -> None:
    grid = pairing_keys(_data())
    assert sorted(_device(grid, DEV_A)["keys"]) == sorted([P1, P2])
    assert _device(grid, DEV_B)["keys"] == [P1]


def test_proxies_and_devices_are_named_and_sorted_by_name() -> None:
    grid = pairing_keys(_data())
    assert [p["name"] for p in grid["proxies"]] == ["Proxy Attic", "Proxy Laundry"]
    assert [d["name"] for d in grid["devices"]] == ["Madoka attic", "Madoka cellar"]


def test_the_proxy_holding_the_connection_is_said_whatever_the_spelling() -> None:
    grid = pairing_keys(_data())
    assert _device(grid, DEV_A)["held"] == [P1]
    assert _device(grid, DEV_B)["held"] == []


def test_a_proxy_that_says_nothing_is_not_a_proxy_without_keys() -> None:
    grid = pairing_keys(
        _data(
            proxies_health=[_health(P1), _health(P2), _health(P3, online=False)],
            telemetry=[
                ProxyTelemetry(P1, bonds={DEV_A}),
                ProxyTelemetry(P2, bonds=set()),
                # Reports its failures, not its keys.
                ProxyTelemetry(P3, smp_failures={}),
            ],
        )
    )
    reported = {p["source"]: p["reported"] for p in grid["proxies"]}
    assert reported == {P1: True, P2: True, P3: False}


def test_a_device_with_no_key_anywhere_has_no_row() -> None:
    grid = pairing_keys(
        _data(proxies=[ProxySlots(P1, "raw", 3, 2, ["C3:EB:49:65:67:55"])])
    )
    assert {d["address"] for d in grid["devices"]} == {DEV_A, DEV_B}


def test_an_unknown_device_is_marked_and_comes_last() -> None:
    """Unnamed and unknown are different facts, as everywhere else."""
    grid = pairing_keys(_data(device_names={DEV_B: ""}))
    assert [d["address"] for d in grid["devices"]] == [DEV_B, DEV_A]
    assert _device(grid, DEV_B)["known"] is True
    assert _device(grid, DEV_A)["known"] is False


def test_a_scanner_that_cannot_connect_has_no_column_unless_it_reports_keys() -> None:
    passive = [_health(P1), _health(P2, connectable=False), _health(P3, connectable=False)]
    grid = pairing_keys(
        _data(
            proxies_health=passive,
            telemetry=[
                ProxyTelemetry(P1, bonds={DEV_A}),
                ProxyTelemetry(P3, bonds={DEV_B}),
            ],
        )
    )
    assert {p["source"] for p in grid["proxies"]} == {P1, P3}


def test_a_proxy_nobody_renamed_keeps_its_own_name() -> None:
    grid = pairing_keys(
        _data(proxies_health=[_health(P1, name="atomemesh")], telemetry=[],
              proxy_display_names={})
    )
    assert grid == {
        "proxies": [{"source": P1, "name": "atomemesh", "reported": False}],
        "devices": [],
    }


# --- the command ------------------------------------------------------------


class _Connection:
    result = None
    error = None

    def send_result(self, msg_id, result) -> None:
        self.result = (msg_id, result)

    def send_error(self, msg_id, code, message) -> None:
        self.error = (msg_id, code, message)


def _ask(data, *, loaded=True):
    stand_in = SimpleNamespace(data=data)
    coordinator = SimpleNamespace(
        pairing_keys=lambda: BlueSightCoordinator.pairing_keys(stand_in)
    )
    entries = [SimpleNamespace(runtime_data=coordinator)] if loaded else []
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda domain: entries)
    )
    connection = _Connection()
    api.ws_pairing_keys(hass, connection, {"id": 4})
    return connection


def test_the_command_answers_with_plain_json() -> None:
    assert api.KEYS_COMMAND == "bluesight/pairing_keys"
    msg_id, result = _ask(_data()).result
    assert msg_id == 4
    assert result == pairing_keys(_data())
    json.dumps(result)


def test_before_the_first_snapshot_the_grid_is_empty() -> None:
    assert _ask(None).result[1] == {"proxies": [], "devices": []}


def test_without_a_running_integration_it_says_so() -> None:
    assert _ask(None, loaded=False).error[1] == "not_loaded"
