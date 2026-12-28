"""Logic tests for the per-proxy slot sensors.

These run under plain pytest on any platform: the entities are constructed
against a fake coordinator (a bare object exposing ``.data``), so no ``hass``
fixture and no HA test plugin are required. Only entity *logic* is exercised
here (native_value / attributes / availability); wiring is CI-only.
"""
from __future__ import annotations

from custom_components.bluesight.coordinator_data import BlueSightData
from custom_components.bluesight.model import DeviceRef, ProxyHealth, ProxySlots
from custom_components.bluesight.saturation import SaturationWindow
from custom_components.bluesight.sensor import (
    LastDeviceSeenSensor,
    SaturationSensor,
    SlotsFreeSensor,
    SlotsUsedSensor,
)


class _FakeCoordinator:
    def __init__(self, data: BlueSightData) -> None:
        self.data = data
        self.last_update_success = True


def _coord(*proxies: ProxySlots) -> _FakeCoordinator:
    return _FakeCoordinator(BlueSightData(proxies=list(proxies), incidents=[]))


def _coord_health(*health: ProxyHealth) -> _FakeCoordinator:
    return _FakeCoordinator(
        BlueSightData(proxies=[], incidents=[], proxies_health=list(health))
    )


def test_slots_used_native_value_and_attributes() -> None:
    proxy = ProxySlots("AA:BB", "proxy-a", 3, 1, ["11:22", "33:44"])
    sensor = SlotsUsedSensor(_coord(proxy), "AA:BB")

    assert sensor.native_value == 2  # used = slots - free = 3 - 1
    assert sensor.unique_id == "AA:BB_slots_used"
    assert sensor.extra_state_attributes == {
        "total": 3,
        "free": 1,
        "allocated": ["11:22", "33:44"],
        "allocated_devices": [
            {"address": "11:22", "name": "", "device_id": None, "path": None, "history": None, "usual": None},
            {"address": "33:44", "name": "", "device_id": None, "path": None, "history": None, "usual": None},
        ],
        "source": "AA:BB",
    }


def test_the_named_slots_are_kept_out_of_the_recorder() -> None:
    """They carry signal and 24 h counts, which move without a slot changing
    hands, and each move would be a fresh copy in the database. The addresses
    stay recorded: who held a slot last night is worth asking the history."""
    unrecorded = SlotsUsedSensor._unrecorded_attributes
    assert "allocated_devices" in unrecorded
    assert "allocated" not in unrecorded


def test_slots_free_native_value() -> None:
    proxy = ProxySlots("AA:BB", "proxy-a", 3, 1, ["11:22", "33:44"])
    sensor = SlotsFreeSensor(_coord(proxy), "AA:BB")

    assert sensor.native_value == 1
    assert sensor.unique_id == "AA:BB_slots_free"


def test_available_true_when_proxy_present() -> None:
    proxy = ProxySlots("AA:BB", "proxy-a", 3, 3, [])
    sensor = SlotsUsedSensor(_coord(proxy), "AA:BB")
    assert sensor.available is True


def test_unavailable_when_proxy_absent() -> None:
    # Coordinator no longer reports this source: sensor goes unavailable and
    # its value/attributes degrade to None rather than raising.
    sensor = SlotsUsedSensor(_coord(), "AA:BB")
    assert sensor.available is False
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


def test_free_sensor_unavailable_when_proxy_absent() -> None:
    sensor = SlotsFreeSensor(_coord(), "AA:BB")
    assert sensor.available is False
    assert sensor.native_value is None


def test_device_info_groups_by_source() -> None:
    proxy = ProxySlots("AA:BB", "proxy-a", 3, 3, [])
    used = SlotsUsedSensor(_coord(proxy), "AA:BB")
    free = SlotsFreeSensor(_coord(proxy), "AA:BB")

    assert used.device_info == free.device_info
    assert used.device_info["identifiers"] == {("bluesight", "AA:BB")}
    assert used.device_info["name"] == "proxy-a"


def test_last_device_seen_native_value_and_attributes() -> None:
    health = ProxyHealth("AA:BB", "proxy-a", True, True, 12.6, 4)
    sensor = LastDeviceSeenSensor(_coord_health(health), "AA:BB")

    assert sensor.native_value == 13  # round(12.6)
    assert sensor.unique_id == "AA:BB_last_device_seen"
    assert sensor.available is True
    assert sensor.extra_state_attributes == {
        "device_count": 4,
        "connectable": True,
        "online": True,
    }
    # Grouped under the same per-proxy device as the slot sensors.
    assert sensor.device_info["identifiers"] == {("bluesight", "AA:BB")}
    assert sensor.device_info["name"] == "proxy-a"


def test_last_device_seen_offline_proxy_still_reported() -> None:
    # A proxy present in health but flagged offline still reports its value.
    health = ProxyHealth("AA:BB", "proxy-a", False, False, 200.4, 0)
    sensor = LastDeviceSeenSensor(_coord_health(health), "AA:BB")

    assert sensor.native_value == 200
    assert sensor.extra_state_attributes == {
        "device_count": 0,
        "connectable": False,
        "online": False,
    }


def test_last_device_seen_unavailable_when_absent() -> None:
    # Source dropped out of the health snapshot entirely.
    sensor = LastDeviceSeenSensor(_coord_health(), "AA:BB")
    assert sensor.available is False
    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


# --- the published slot attributes ------------------------------------------


def _slots_used_attrs(proxy: ProxySlots) -> dict:
    return SlotsUsedSensor(_coord(proxy), proxy.source).extra_state_attributes


def test_allocated_is_still_exactly_what_0_5_0_published() -> None:
    """A regression guard on a contract, not a description of the code.

    `allocated` has been published since 0.1 and user automations read it, so
    adding `allocated_devices` beside it must leave it byte-identical: a plain
    list of the raw address strings habluetooth reported, in habluetooth's
    order and habluetooth's spelling, and a copy rather than the live list.
    """
    proxy = ProxySlots(
        "AA:BB", "proxy-a", 3, 1, ["11:22", "33:44"],
        {"11:22": DeviceRef("Madoka salon", "dev_1")},
    )
    allocated = _slots_used_attrs(proxy)["allocated"]

    assert allocated == ["11:22", "33:44"]
    assert type(allocated) is list
    assert [type(a) for a in allocated] == [str, str]
    assert allocated is not proxy.allocated   # a copy, not the live list


def test_allocated_and_allocated_devices_describe_the_same_slots() -> None:
    """The two attributes are two views of one fact and must never disagree.

    `allocated_devices` is derived from `allocated` in the model, so this is a
    guard on the published surface rather than on arithmetic: if the two ever
    came apart, an automation reading one and a dashboard reading the other
    would show different fleets.
    """
    proxy = ProxySlots(
        "AA:BB", "proxy-a", 3, 0, ["11:22", "33:44", "55:66"],
        {"33:44": DeviceRef("Madoka salon", "dev_1")},
    )
    attrs = _slots_used_attrs(proxy)
    assert [e["address"] for e in attrs["allocated_devices"]] == attrs["allocated"]


def test_allocated_devices_names_the_slots_it_can_and_says_so_when_it_cannot():
    proxy = ProxySlots(
        "AA:BB", "proxy-a", 3, 0,
        ["C3:EB:49:65:67:55", "1C:54:9E:8E:1D:2C", "1C:54:9E:90:E3:0E"],
        {
            "1C:54:9E:8E:1D:2C": DeviceRef("Madoka salon", "dev_salon"),
            "1C:54:9E:90:E3:0E": DeviceRef("Madoka parents", "dev_parents"),
        },
    )
    assert _slots_used_attrs(proxy)["allocated_devices"] == [
        # The saturated proxy from the field report: one of the three slots is
        # held by an address Home Assistant knows nothing about.
        {"address": "C3:EB:49:65:67:55", "name": "", "device_id": None, "path": None, "history": None, "usual": None},
        {"address": "1C:54:9E:8E:1D:2C", "name": "Madoka salon", "device_id": "dev_salon", "path": None, "history": None, "usual": None},
        {"address": "1C:54:9E:90:E3:0E", "name": "Madoka parents", "device_id": "dev_parents", "path": None, "history": None, "usual": None},
    ]


def test_allocated_devices_is_present_and_empty_on_an_idle_proxy() -> None:
    """Present, not absent: `state_attr()` returning None instead of an empty
    list is a different shape for templates to handle, and the card iterates
    it unconditionally."""
    attrs = _slots_used_attrs(ProxySlots("AA:BB", "proxy-a", 3, 3))
    assert attrs["allocated"] == []
    assert attrs["allocated_devices"] == []


def test_the_published_attributes_are_json_shaped() -> None:
    """They go into the recorder and over the websocket, so every value has to
    survive `json.dumps` -- a dataclass would not."""
    import json

    proxy = ProxySlots(
        "AA:BB", "proxy-a", 3, 2, ["11:22"], {"11:22": DeviceRef("Madoka", "dev_1")}
    )
    assert json.loads(json.dumps(_slots_used_attrs(proxy)))["allocated_devices"] == [
        {"address": "11:22", "name": "Madoka", "device_id": "dev_1", "path": None, "history": None, "usual": None}
    ]


# --- saturation -------------------------------------------------------------
#
# The pressure reading: how much of the last day a proxy spent with nowhere to
# put a connection. Nothing detects on it, so the entity IS the feature -- if
# it reports the wrong number there is no incident downstream to catch it.


def _saturated_window(saturated_s: float, span_s: float) -> SaturationWindow:
    """A window observed for ``span_s``, of which ``saturated_s`` was full."""
    now = [0.0]
    w = SaturationWindow(window_s=86400.0, clock=lambda: now[0])
    w.record(True)
    now[0] += saturated_s
    w.record(False)
    now[0] += span_s - saturated_s
    return w


class _SaturationCoordinator(_FakeCoordinator):
    def __init__(self, window: SaturationWindow | None) -> None:
        super().__init__(BlueSightData(proxies=[], incidents=[]))
        self._window = window

    def saturation_for(self, source: str) -> SaturationWindow | None:
        return self._window


def test_saturation_is_reported_as_a_percentage() -> None:
    """A ratio reads as a percentage everywhere else in Home Assistant, and
    this number is meant to be skimmed on a dashboard."""
    sensor = SaturationSensor(_saturation_coord(250.0, 1000.0), "AA:BB")

    assert sensor.native_value == 25.0
    assert sensor.native_unit_of_measurement == "%"
    assert sensor.unique_id == "AA:BB_saturation_24h"


def _saturation_coord(saturated_s: float, span_s: float) -> _SaturationCoordinator:
    return _SaturationCoordinator(_saturated_window(saturated_s, span_s))


def test_a_proxy_never_seen_reports_nothing_rather_than_zero() -> None:
    """Zero would claim the proxy has been comfortable all day. It has not
    been watched at all, which is a different statement."""
    sensor = SaturationSensor(_SaturationCoordinator(None), "AA:BB")

    assert sensor.native_value is None
    assert sensor.extra_state_attributes is None


def test_the_attributes_carry_what_a_ratio_cannot_say() -> None:
    """Ten brief squeezes and one long lockout give the same percentage. The
    worst stretch and the episode count are what tell them apart, and picking
    a threshold later needs all three."""
    sensor = SaturationSensor(_saturation_coord(250.0, 1000.0), "AA:BB")
    attrs = sensor.extra_state_attributes

    assert attrs["longest_saturated_s"] == 250.0
    assert attrs["episodes"] == 1
    assert attrs["observed_s"] == 1000.0
    assert attrs["window_s"] == 86400.0


def test_the_reading_says_how_much_evidence_it_rests_on() -> None:
    """A proxy adopted a minute ago and full ever since reads 100%, which is
    true and useless without knowing it covers sixty seconds."""
    sensor = SaturationSensor(_saturation_coord(60.0, 60.0), "AA:BB")

    assert sensor.native_value == 100.0
    assert sensor.extra_state_attributes["observed_s"] == 60.0


# --- one device, one name ----------------------------------------------------


def test_a_slot_sensor_names_its_device_as_the_health_sensors_do() -> None:
    """A proxy that is offline when its entities are created is in the health
    snapshot and not in the slot one. Every entity on a device must give the
    registry the same name, or it keeps whichever was written last -- here, a
    MAC over the name the proxy had."""
    health = ProxyHealth("AA:BB", "proxy-a", True, False, 120.0, 0)
    sensor = SlotsUsedSensor(_coord_health(health), "AA:BB")
    assert sensor.device_info["name"] == "proxy-a"



# --- connections across the fleet -------------------------------------------


class _HistoryCoordinator:
    def __init__(self, history, data: BlueSightData) -> None:
        self.connection_history = history
        self.data = data
        self.last_update_success = True


def _history_with(*connections: tuple[str, str]):
    """A history in which each (proxy, device) pair connected once, in order."""
    from custom_components.bluesight.history import ConnectionHistory

    clock = [0.0]
    history = ConnectionHistory(86400.0, lambda: clock[0])
    history.update([])
    for source, address in connections:
        clock[0] += 10
        history.update([(source, address)])
        clock[0] += 10
        history.update([])
    return history


def test_connections_total_the_fleet_and_rank_the_busiest_first() -> None:
    from custom_components.bluesight.sensor import ConnectionsSensor

    history = _history_with(
        ("P1", "AA"), ("P2", "AA"), ("P1", "AA"), ("P1", "BB")
    )
    data = BlueSightData(
        device_names={"AA": "Plant sensor"},
        proxy_display_names={"P1": "Proxy Salon"},
    )
    sensor = ConnectionsSensor(_HistoryCoordinator(history, data))

    assert sensor.native_value == 4
    assert sensor.unique_id == "bluesight_connections_24h"
    attrs = sensor.extra_state_attributes
    assert attrs["devices"] == [
        {
            "address": "AA",
            "name": "Plant sensor",
            "connections": 3,
            "proxy_changes": 2,
            # Named as the user names the proxy; the address when unnamed.
            "proxies": ["Proxy Salon", "P2"],
            # All three inside the last hour, so they land in the last bucket.
            "hourly": [0] * 23 + [3],
        },
        {
            "address": "BB",
            "name": "",
            "connections": 1,
            "proxy_changes": 0,
            "proxies": ["Proxy Salon"],
            "hourly": [0] * 23 + [1],
        },
    ]
    assert attrs["window_s"] == 86400.0


def test_connections_are_unknown_before_anything_was_watched() -> None:
    from custom_components.bluesight.history import ConnectionHistory
    from custom_components.bluesight.sensor import ConnectionsSensor

    history = ConnectionHistory(86400.0, lambda: 0.0)
    sensor = ConnectionsSensor(_HistoryCoordinator(history, BlueSightData()))
    assert sensor.native_value is None


def test_the_device_list_is_capped_and_kept_out_of_the_recorder() -> None:
    from custom_components.bluesight.sensor import (
        CONNECTIONS_LISTED,
        ConnectionsSensor,
    )

    history = _history_with(
        *(("P1", f"{i:02X}") for i in range(CONNECTIONS_LISTED + 5))
    )
    sensor = ConnectionsSensor(_HistoryCoordinator(history, BlueSightData()))
    assert sensor.native_value == CONNECTIONS_LISTED + 5
    assert len(sensor.extra_state_attributes["devices"]) == CONNECTIONS_LISTED
    assert "devices" in sensor._unrecorded_attributes
