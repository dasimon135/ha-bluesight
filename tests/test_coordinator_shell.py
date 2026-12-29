"""Shell-logic tests for BlueSightCoordinator.

These exercise the coordinator's own (non-HA-runtime) helpers by bypassing
``__init__`` and injecting fakes, so no real ``hass`` fixture is required.
They still import Home Assistant core; guard with ``importorskip`` so the
default pure suite stays green even on a box where HA core cannot import.
The genuinely HA-runtime bits (``_handle_push`` scheduling on the loop,
``_async_update_data`` and ``async_shutdown``) are only verifiable on
CI/Linux. The registry-backed availability path (``_build_device_index`` and
``_device_is_alive``) is covered here with lightweight fakes for the device
registry, entity registry and state machine, so it stays Windows-runnable.
"""
import asyncio

import pytest

pytest.importorskip("homeassistant.helpers.update_coordinator")

from custom_components.bluesight import coordinator as coordinator_module
from custom_components.bluesight.action_ledger import ActionLedger
from custom_components.bluesight.coordinator import BlueSightCoordinator
from custom_components.bluesight.device_index import DeviceIndex
from custom_components.bluesight.history import ConnectionHistory
from custom_components.bluesight.model import IncidentKind, ProxyHealth, ProxySlots
from custom_components.bluesight.path import PathTracker
from custom_components.bluesight.storm_signal import ReleaseTracker
from custom_components.bluesight.telemetry import CounterDeltas, ProxyTelemetry
from custom_components.bluesight.telemetry_reader import (
    BONDS_NAME,
    SLOTS_NAME,
    SMP_NAME,
)
from custom_components.bluesight.usual_proxy import UsualProxyTracker
from custom_components.bluesight.window import FailureWindow


class _FakeStore:
    """Stands in for ``homeassistant.helpers.storage.Store``.

    The real one writes to disk after a delay; here the last asked-for payload
    is simply kept, and every ask is counted, which is what the tests assert
    on -- how often the map is written out is the coordinator's business, not
    the delay's. See ``_save_last_seen``.
    """

    def __init__(self, loaded=None) -> None:
        self._loaded = loaded
        self.saved: dict | None = None
        self.delays: list[float] = []

    async def async_load(self):
        return self._loaded

    def async_delay_save(self, payload, delay=0) -> None:
        self.saved = payload()
        self.delays.append(delay)

    async def async_save(self, data) -> None:
        """The immediate write, as opposed to the asked-for one above."""
        self.written = data


def _bare_coordinator() -> BlueSightCoordinator:
    """A coordinator instance without HA wiring (no hass, no habluetooth)."""
    c = object.__new__(BlueSightCoordinator)
    # When each proxy was last seen online, in wall clock and persisted: the
    # retirement Repair's clock, which must survive a restart.
    c._last_seen_wall = {}
    c._store = _FakeStore()
    c._last_save_at = float("-inf")
    c._window = FailureWindow(window_s=300, threshold=5, clock=lambda: 0.0)
    c._release_tracker = ReleaseTracker()
    c._availability_degraded = False
    c._stopped = False
    c._push_handle = None
    # Proxy-health wiring (Task 7).
    c._stalled_threshold_s = 180.0
    c._reboot_window = FailureWindow(window_s=600, threshold=3, clock=lambda: 0.0)
    c._last_online = {}
    c._offline_grace_s = 0.0
    c._names = {}
    c._connectable = {}
    # Proxy telemetry (v1.5). The deltas object outlives the snapshot, so a
    # bare coordinator needs its own rather than sharing one.
    c._counter_deltas = CounterDeltas()
    c._idle_threshold_s = 300.0
    # Below `_window`'s threshold of 5, as it ships: BOND_LOST is meant to
    # reach its verdict before the storm it would otherwise be reported as.
    c._bond_threshold = 3
    # Per-proxy saturation windows, created lazily by `_snapshot`. Empty here
    # for the same reason the real coordinator starts empty: a proxy has no
    # pressure history until it has been seen.
    c._saturation = {}
    c._path_tracker = PathTracker()
    c._history = ConnectionHistory(
        86400.0, lambda: coordinator_module.time.monotonic()
    )
    c._usual_proxy = UsualProxyTracker(lambda: coordinator_module.time.monotonic())
    # Through the module attribute, as `_history`, so a test that pins
    # `time.monotonic` moves the ledger's clock with the snapshot's.
    c.ledger = ActionLedger(lambda: coordinator_module.time.monotonic())
    return c


class _FakeAdapter:
    """Records start()/stop() so subscription lifecycle is observable."""

    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


def test_every_tunable_is_a_constructor_argument():
    """`async_setup_entry` builds the coordinator with
    `**{name: opts[name] for name in OPTION_DEFAULTS}`, and no local test runs
    that line. A tunable added to the table and not to the constructor -- or
    renamed on one side -- would be a TypeError at setup on a real install."""
    import inspect

    from custom_components.bluesight.const import OPTION_DEFAULTS

    parameters = inspect.signature(BlueSightCoordinator.__init__).parameters
    assert set(OPTION_DEFAULTS) <= set(parameters)


def test_name_for_falls_back_to_source():
    assert _bare_coordinator()._name_for("AA:BB:CC") == "AA:BB:CC"


def test_name_for_uses_the_last_seen_scanner_name():
    """Every entity on a proxy device must report the same device name, so the
    slot sensors have to see the friendly name the health snapshot carries."""
    c = _bare_coordinator()
    c._names = {"AA:BB:CC": "proxy-salon"}
    assert c._name_for("aa:bb:cc") == "proxy-salon"


def test_forget_proxy_drops_a_tracked_source():
    c = _bare_coordinator()
    c._last_online = {"AA:BB:CC": 0.0}
    c._names = {"AA:BB:CC": "proxy-salon"}
    assert c.forget_proxy("aa:bb:cc") is True
    assert c.tracked_sources == set()
    assert c._names == {}
    assert c.forget_proxy("AA:BB:CC") is False


def test_snapshot_flags_ghost_slot(monkeypatch):
    c = _bare_coordinator()

    class _FakeAlloc:
        source, slots, free, allocated = "AA", 3, 2, ["11:22"]

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return [_FakeAlloc()]

        def async_current_scanners(self):
            return []

    c._manager = _FakeMgr()
    c.hass = object()
    # Isolate the ghost-detection wiring: stub the registry access and force
    # the device to read as dead so a ghost incident must be produced.
    c._build_device_index = lambda: DeviceIndex({}, {})
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)
    c._device_is_alive = lambda address, mac_index, ent_reg: False

    data = c._snapshot()
    assert [p.name for p in data.proxies] == ["AA"]   # _name_for fallback
    assert any(i.kind is IncidentKind.GHOST_SLOT for i in data.incidents)


def _dead_device_coordinator(monkeypatch, allocated: list[str]):
    """The ghost-slot setup with an allocation list the test can change between
    snapshots, the device reading unavailable throughout."""
    c = _bare_coordinator()

    class _FakeAlloc:
        source, slots, free = "AA", 3, 2

        @property
        def allocated(self):
            return list(allocated)

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return [_FakeAlloc()]

        def async_current_scanners(self):
            return []

    c._manager = _FakeMgr()
    c.hass = object()
    c._build_device_index = lambda: DeviceIndex({}, {})
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)
    c._device_is_alive = lambda address, mac_index, ent_reg: False
    return c


@pytest.mark.parametrize("quiet", [False, True])
def test_a_quiet_address_release_is_not_a_storm_failure(monkeypatch, quiet):
    """A reload or a pause releases the device's slot while its entities read
    unavailable: exactly what the release tracker books as a failed
    connection. When BlueSight did it, nothing is booked. The unquiet case is
    the control that shows the same release would otherwise count."""
    allocated = ["11:22"]
    c = _dead_device_coordinator(monkeypatch, allocated)
    c._snapshot()
    if quiet:
        c.ledger.record_reload("11:22")
    allocated.clear()
    c._snapshot()
    assert c.storm_window.count("11:22") == (0 if quiet else 1)


def test_a_quiet_address_held_while_unavailable_is_not_a_ghost(monkeypatch):
    c = _dead_device_coordinator(monkeypatch, ["11:22"])
    c.ledger.record_reload("11:22")
    data = c._snapshot()
    assert not any(i.kind is IncidentKind.GHOST_SLOT for i in data.incidents)


def _saturation_after_one_snapshot(monkeypatch, *, slots, free):
    """The saturation window for proxy "AA" after one snapshot, or None."""
    c = _bare_coordinator()

    class _FakeAlloc:
        source, allocated = "AA", []

    _FakeAlloc.slots, _FakeAlloc.free = slots, free

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return [_FakeAlloc()]

        def async_current_scanners(self):
            return []

    c._manager = _FakeMgr()
    c.hass = object()
    c._build_device_index = lambda: DeviceIndex({}, {})
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)
    c._snapshot()
    return c.saturation_for("AA")


def test_a_full_proxy_is_recorded_as_saturated(monkeypatch):
    window = _saturation_after_one_snapshot(monkeypatch, slots=3, free=0)
    assert window is not None
    assert window.episodes() == 1


def test_a_scan_only_proxy_has_no_saturation_reading(monkeypatch):
    """habluetooth registers a non-connectable scanner with slots=0, free=0.

    "No free slot" is true of it and means nothing: it has no slots to run out
    of. Recording it made every passive scanner read 100 % saturated, forever.
    No window at all, so the sensor reads unknown -- zero would be a claim too.
    """
    assert _saturation_after_one_snapshot(monkeypatch, slots=0, free=0) is None


# --- Registry-backed availability: fakes for dr/er/states ---------------

class _FakeDevice:
    def __init__(
        self,
        device_id,
        *,
        connections=(),
        identifiers=(),
        name=None,
        name_by_user=None,
    ):
        self.id = device_id
        self.connections = set(connections)
        self.identifiers = set(identifiers)
        # What the card shows for an allocated address. `name_by_user` wins.
        self.name = name
        self.name_by_user = name_by_user


class _FakeDeviceRegistry:
    def __init__(self, devices):
        # Mirrors dr.async_get(hass).devices.values().
        self.devices = {d.id: d for d in devices}


class _FakeEntry:
    def __init__(self, entity_id, original_name=None):
        self.entity_id = entity_id
        # The telemetry reader discovers sensors by `original_name`; the
        # availability path never looks at it.
        self.original_name = original_name


class _FakeState:
    def __init__(self, state):
        self.state = state


class _FakeStates:
    def __init__(self, mapping):
        self._mapping = mapping

    def get(self, entity_id):
        return self._mapping.get(entity_id)


class _FakeConfigEntry:
    """The one config-entry attribute the coordinator reads."""

    def __init__(self, data):
        self.data = data


class _FakeConfigEntries:
    def __init__(self, entries):
        self._entries = [_FakeConfigEntry(d) for d in entries]

    def async_entries(self, domain=None):
        return list(self._entries)


class _FakeHass:
    def __init__(self, states, scanner_entries=()):
        self.states = _FakeStates(states)
        self.config_entries = _FakeConfigEntries(scanner_entries)


def _wire_registries(
    monkeypatch, *, devices, entries_by_device, states, scanner_entries=()
):
    """Point coordinator_module's dr/er at fakes and return a hass fake."""
    dev_reg = _FakeDeviceRegistry(devices)
    monkeypatch.setattr(coordinator_module.dr, "async_get", lambda hass: dev_reg)
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: object())
    monkeypatch.setattr(
        coordinator_module.er,
        "async_entries_for_device",
        lambda reg, device_id, include_disabled_entities=False: entries_by_device.get(
            device_id, []
        ),
    )
    return _FakeHass(states, scanner_entries)


def test_build_device_index_scans_identifiers_and_connections(monkeypatch):
    c = _bare_coordinator()
    devices = [
        # madoka: MAC lives in identifiers, connections empty (real registry).
        _FakeDevice("dev_madoka", identifiers={("daikin_madoka", "1C:54:9E:8E:1D:2C")}),
        # other integration: MAC lives in a Bluetooth connection.
        _FakeDevice(
            "dev_other",
            connections={(coordinator_module.dr.CONNECTION_BLUETOOTH, "AA:BB:CC:DD:EE:FF")},
        ),
        # non-MAC identifier must be ignored (no pollution).
        _FakeDevice("dev_cloud", identifiers={("some_cloud", "account-12345")}),
    ]
    c.hass = _wire_registries(
        monkeypatch, devices=devices, entries_by_device={}, states={}
    )
    index = c._build_device_index().peripherals
    # Both MAC shapes resolve; lookup is case-insensitive via normalize.
    assert index["1C:54:9E:8E:1D:2C"] == "dev_madoka"
    assert index["AA:BB:CC:DD:EE:FF"] == "dev_other"
    # The non-MAC identifier did not land in the index.
    assert "ACCOUNT-12345" not in index
    assert len(index) == 2


class _IterableDeviceRegistry:
    """The registry as newer Home Assistant exposes it: iterating `devices`
    yields the entries, and the mapping methods are deprecated (they log a
    warning today and stop working in 2027.9)."""

    class _Devices:
        def __init__(self, devices):
            self._devices = list(devices)

        def __iter__(self):
            return iter(self._devices)

        def values(self):
            pytest.fail("the deprecated mapping API was used")

    def __init__(self, devices):
        self.devices = self._Devices(devices)


def test_build_device_index_reads_a_registry_that_iterates_entries(monkeypatch):
    c = _bare_coordinator()
    c.hass = object()
    registry = _IterableDeviceRegistry(
        [_FakeDevice("dev", identifiers={("daikin_madoka", "1C:54:9E:8E:1D:2C")})]
    )
    monkeypatch.setattr(coordinator_module.dr, "async_get", lambda hass: registry)
    assert c._build_device_index().peripherals == {"1C:54:9E:8E:1D:2C": "dev"}
    assert c._availability_degraded is False


def test_build_device_index_ignores_non_bluetooth_connections(monkeypatch):
    # A device with BOTH a Bluetooth MAC and a network (wifi) MAC connection:
    # only the Bluetooth one may be indexed, or a BLE allocation could collide
    # with some dead device's wifi MAC and be falsely flagged as a ghost.
    from homeassistant.helpers.device_registry import (
        CONNECTION_BLUETOOTH,
        CONNECTION_NETWORK_MAC,
    )

    c = _bare_coordinator()
    devices = [
        _FakeDevice(
            "dev_dual",
            connections={
                (CONNECTION_BLUETOOTH, "AA:BB:CC:DD:EE:FF"),
                (CONNECTION_NETWORK_MAC, "11:22:33:44:55:66"),
            },
        ),
    ]
    c.hass = _wire_registries(
        monkeypatch, devices=devices, entries_by_device={}, states={}
    )
    index = c._build_device_index().peripherals
    assert index["AA:BB:CC:DD:EE:FF"] == "dev_dual"   # Bluetooth: indexed
    assert "11:22:33:44:55:66" not in index           # network MAC: ignored
    assert len(index) == 1


def test_device_is_alive_true_when_address_not_registered(monkeypatch):
    c = _bare_coordinator()
    c.hass = _wire_registries(
        monkeypatch, devices=[], entries_by_device={}, states={}
    )
    ent_reg = coordinator_module.er.async_get(c.hass)
    # Address maps to no device -> conservative alive (never flag unmanaged).
    assert c._device_is_alive("11:22:33:44:55:66", {}, ent_reg) is True
    assert c._availability_degraded is False


def test_device_is_alive_true_for_working_thermostat(monkeypatch):
    # The exact false-positive case: a working madoka whose climate entity is
    # 'off' (not advertising because it holds a slot) must read as ALIVE.
    c = _bare_coordinator()
    mac = "1C:54:9E:8E:1D:2C"
    devices = [_FakeDevice("dev_madoka", identifiers={("daikin_madoka", mac)})]
    c.hass = _wire_registries(
        monkeypatch,
        devices=devices,
        entries_by_device={"dev_madoka": [_FakeEntry("climate.madoka1")]},
        states={"climate.madoka1": _FakeState("off")},
    )
    ent_reg = coordinator_module.er.async_get(c.hass)
    index = c._build_device_index().peripherals
    assert c._device_is_alive(mac, index, ent_reg) is True


def test_device_is_alive_false_when_all_entities_unavailable(monkeypatch):
    # A genuinely dead device: every entity is 'unavailable' -> ghost.
    c = _bare_coordinator()
    mac = "1C:54:9E:90:E3:0E"
    devices = [_FakeDevice("dev_dead", identifiers={("daikin_madoka", mac)})]
    c.hass = _wire_registries(
        monkeypatch,
        devices=devices,
        entries_by_device={
            "dev_dead": [_FakeEntry("climate.parents"), _FakeEntry("sensor.parents_rssi")]
        },
        states={
            "climate.parents": _FakeState("unavailable"),
            "sensor.parents_rssi": _FakeState("unavailable"),
        },
    )
    ent_reg = coordinator_module.er.async_get(c.hass)
    index = c._build_device_index().peripherals
    assert c._device_is_alive(mac, index, ent_reg) is False


def test_device_is_alive_fails_toward_alive_and_flags_degraded(monkeypatch, caplog):
    c = _bare_coordinator()

    class _BoomReg:
        pass

    def _boom(reg, device_id, include_disabled_entities=False):
        raise RuntimeError("entity registry not yet loaded")

    monkeypatch.setattr(coordinator_module.er, "async_entries_for_device", _boom)
    c.hass = _FakeHass({})
    with caplog.at_level("WARNING"):
        result = c._device_is_alive("AA:BB:CC:DD:EE:FF", {"AA:BB:CC:DD:EE:FF": "dev"}, _BoomReg())
    assert result is True
    assert c._availability_degraded is True
    assert any(r.levelname == "WARNING" for r in caplog.records)


# --- I1: async_setup must not leak the subscription on refresh failure ----

def test_async_setup_starts_subscription_after_successful_refresh():
    c = _bare_coordinator()
    c._adapter = _FakeAdapter()
    c._scanner_adapter = _FakeAdapter()
    order = []

    async def _ok_refresh():
        order.append("refresh")

    c.async_config_entry_first_refresh = _ok_refresh
    c._adapter.start = lambda: order.append("start")  # type: ignore[method-assign]

    asyncio.run(c.async_setup())
    assert order == ["refresh", "start"]   # refresh strictly before start
    assert c._scanner_adapter.started is True   # scanner subscription started too


def test_async_setup_does_not_start_subscription_if_first_refresh_fails():
    c = _bare_coordinator()
    c._adapter = _FakeAdapter()
    c._scanner_adapter = _FakeAdapter()

    async def _boom_refresh():
        raise RuntimeError("first refresh failed (ConfigEntryNotReady)")

    c.async_config_entry_first_refresh = _boom_refresh

    with pytest.raises(RuntimeError):
        asyncio.run(c.async_setup())
    # Refresh-before-start ordering means no callback was ever registered,
    # so there is nothing to leak.
    assert c._adapter.started is False
    assert c._scanner_adapter.started is False


# --- Task 7: proxy-health wiring -----------------------------------------

class _ImmediateLoopHass:
    """hass fake whose loop runs call_soon_threadsafe synchronously, so the
    marshalled reboot record is observable without a real event loop."""

    class _Loop:
        def call_soon_threadsafe(self, fn, *args):
            fn(*args)

    def __init__(self, is_stopping=False):
        self.loop = self._Loop()
        self.is_stopping = is_stopping


def test_record_reboot_schedules_normalized_window_record():
    # The scanner-registration callback may fire from an executor thread, so
    # _record_reboot must marshal onto the loop rather than mutate the window
    # directly. With a synchronous loop fake we can assert the record landed,
    # and that the source was normalized (lowercase in -> uppercase key).
    c = _bare_coordinator()
    c.hass = _ImmediateLoopHass()
    source = "aa:bb:cc:dd:ee:ff"
    assert c._reboot_window.count("AA:BB:CC:DD:EE:FF") == 0
    c._record_reboot(source)
    assert c._reboot_window.count("AA:BB:CC:DD:EE:FF") == 1
    # The lowercase form is NOT a separate key.
    assert c._reboot_window.count(source) == 0


def test_record_reboot_marshals_the_booking_not_the_raw_record():
    """What crosses onto the loop is `_book_reboot`, which consults the ledger,
    with the normalized source: recording straight into the window would book
    a reboot BlueSight asked for itself."""
    scheduled: list[tuple] = []

    class _RecordingLoop:
        def call_soon_threadsafe(self, fn, *args):
            scheduled.append((fn, args))

    c = _bare_coordinator()
    c.hass = _ImmediateLoopHass()
    c.hass.loop = _RecordingLoop()
    c._record_reboot("aa:bb:cc:dd:ee:ff")
    assert scheduled == [(c._book_reboot, ("AA:BB:CC:DD:EE:FF",))]
    fn, args = scheduled[0]
    fn(*args)
    assert c._reboot_window.count("AA:BB:CC:DD:EE:FF") == 1


def test_an_expected_reboot_is_not_booked():
    """A restart BlueSight asked for is followed by the reboot it caused; that
    one must not count towards a reboot storm."""
    c = _bare_coordinator()
    c.hass = _ImmediateLoopHass()
    c.ledger.record_restart("AA:BB:CC:DD:EE:FF")
    c._record_reboot("aa:bb:cc:dd:ee:ff")
    assert c._reboot_window.count("AA:BB:CC:DD:EE:FF") == 0


def test_snapshot_flags_stalled_proxy_and_records_known_source(monkeypatch):
    c = _bare_coordinator()

    class _FakeScanner:
        # Lowercase source to prove _snapshot normalizes it.
        source = "aa:bb:cc:dd:ee:ff"
        name = "Kitchen proxy"
        connectable = True
        discovered_devices = []

        def time_since_last_detection(self):
            return 500.0   # > 180s stalled threshold

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return []

        def async_current_scanners(self):
            return [_FakeScanner()]

    c._manager = _FakeMgr()
    c.hass = object()
    c._build_device_index = lambda: DeviceIndex({}, {})
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)

    data = c._snapshot()
    assert any(i.kind is IncidentKind.PROXY_STALLED for i in data.incidents)
    # The stalled proxy surfaces in proxies_health and is remembered (normalized)
    # as a known source for future offline detection.
    assert "AA:BB:CC:DD:EE:FF" in c.tracked_sources
    assert [h.source for h in data.proxies_health] == ["AA:BB:CC:DD:EE:FF"]
    # Its friendly name is captured for the slot sensors' DeviceInfo.
    assert c._name_for("AA:BB:CC:DD:EE:FF") == "Kitchen proxy"


def test_record_reboot_is_skipped_while_home_assistant_stops():
    """HA shutdown unregisters every scanner; those are not reboots."""
    c = _bare_coordinator()
    c.hass = _ImmediateLoopHass(is_stopping=True)
    c._record_reboot("AA:BB:CC:DD:EE:FF")
    assert c._reboot_window.count("AA:BB:CC:DD:EE:FF") == 0


def test_push_snapshot_no_ops_once_stopped():
    """A push already queued on the loop must not snapshot a torn-down
    coordinator."""
    c = _bare_coordinator()
    c._stopped = True
    c._snapshot = lambda: pytest.fail("snapshot taken after shutdown")
    c.async_set_updated_data = lambda data: pytest.fail("published after shutdown")
    c._push_snapshot()


class _TimerLoopHass:
    """hass fake whose loop runs thread-safe calls at once and *holds* timers,
    so a burst of pushes and the one snapshot they earn are both observable."""

    class _Handle:
        def __init__(self, fn):
            self.fn, self.cancelled = fn, False

        def cancel(self):
            self.cancelled = True

    class _Loop:
        def __init__(self):
            self.timers = []

        def call_soon_threadsafe(self, fn, *args):
            fn(*args)

        def call_later(self, delay, fn, *args):
            handle = _TimerLoopHass._Handle(lambda: fn(*args))
            self.timers.append((delay, handle))
            return handle

    def __init__(self):
        self.loop = self._Loop()
        self.is_stopping = False


def _pushed_coordinator():
    c = _bare_coordinator()
    c.hass = _TimerLoopHass()
    c._push_handle = None
    published = []
    c._snapshot = lambda: "snapshot"
    c.async_set_updated_data = published.append
    return c, published


def test_a_burst_of_pushes_earns_one_snapshot():
    """habluetooth pushes once per allocation change, and a proxy reconnecting
    its devices changes several in a row. Each snapshot walks the whole device
    registry, so N pushes were N registry walks for one picture."""
    c, published = _pushed_coordinator()
    for _ in range(5):
        c._handle_push()
    [(delay, handle)] = c.hass.loop.timers
    assert 0 < delay <= 1.0            # a diagnostic card, not a control loop
    assert published == []             # nothing yet: the burst may not be over
    handle.fn()
    assert published == ["snapshot"]


def test_a_push_after_the_snapshot_earns_another():
    c, published = _pushed_coordinator()
    c._handle_push()
    c.hass.loop.timers[0][1].fn()
    c._handle_push()
    assert len(c.hass.loop.timers) == 2
    c.hass.loop.timers[1][1].fn()
    assert published == ["snapshot", "snapshot"]


def _offline_coordinator(monkeypatch, *, grace_s, elapsed):
    """A coordinator whose only known proxy went away `elapsed` seconds ago."""
    c = _bare_coordinator()
    c._offline_grace_s = grace_s

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return []

        def async_current_scanners(self):
            return []

    c._manager = _FakeMgr()
    c.hass = object()
    c._build_device_index = lambda: DeviceIndex({}, {})
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: elapsed)
    c._last_online = {"AA:BB:CC:DD:EE:FF": 0.0}
    return c


def test_offline_incident_waits_out_the_grace_period(monkeypatch):
    """An ESPHome proxy drops off the bus for ~20-30s on every OTA update."""
    data = _offline_coordinator(monkeypatch, grace_s=90.0, elapsed=30.0)._snapshot()
    assert not any(i.kind is IncidentKind.PROXY_OFFLINE for i in data.incidents)


def test_offline_incident_fires_after_the_grace_period(monkeypatch):
    data = _offline_coordinator(monkeypatch, grace_s=90.0, elapsed=120.0)._snapshot()
    assert [i.address for i in data.incidents if i.kind is IncidentKind.PROXY_OFFLINE] \
        == ["AA:BB:CC:DD:EE:FF"]


def test_a_proxy_restarted_by_bluesight_is_not_reported_offline(monkeypatch):
    """Missing past the grace, but because BlueSight pressed its restart
    button: that absence is its own doing, not a fault to report."""
    c = _offline_coordinator(monkeypatch, grace_s=90.0, elapsed=120.0)
    c.ledger.record_restart("AA:BB:CC:DD:EE:FF")
    data = c._snapshot()
    assert not any(i.kind is IncidentKind.PROXY_OFFLINE for i in data.incidents)


def test_forgetting_a_proxy_clears_its_offline_incident(monkeypatch):
    c = _offline_coordinator(monkeypatch, grace_s=90.0, elapsed=120.0)
    assert c._snapshot().incidents != []
    assert c.forget_proxy("AA:BB:CC:DD:EE:FF") is True
    assert c._snapshot().incidents == []


def test_snapshot_records_a_release_of_a_dead_device_as_a_failure(monkeypatch):
    """The storm signal: a failed connection releases its slot, so the failure
    is only observable at the release, not as an availability flap."""
    c = _bare_coordinator()
    allocated = ["11:22:33:44:55:66"]

    class _FakeAlloc:
        source, slots, free = "AA:BB:CC:DD:EE:FF", 3, 2

        @property
        def allocated(self):
            return allocated

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return [_FakeAlloc()]

        def async_current_scanners(self):
            return []

    c._manager = _FakeMgr()
    c.hass = object()
    c._build_device_index = lambda: DeviceIndex({}, {})
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)
    c._device_is_alive = lambda address, mac_index, ent_reg: False

    c._snapshot()
    assert c.storm_window.count("11:22:33:44:55:66") == 0
    allocated.clear()               # connection failed, slot released
    c._snapshot()
    assert c.storm_window.count("11:22:33:44:55:66") == 1


# --- Task 8: ESPHome proxy telemetry -------------------------------------
#
# The seam these cover is an address-canonicalisation one, and not the obvious
# one. A Bluetooth proxy is not a BLE peripheral: Home Assistant's ESPHome
# integration registers it with (CONNECTION_NETWORK_MAC, mac_address), and that
# same mac_address string is what habluetooth reports as the remote scanner's
# source. The availability index deliberately refuses network MACs (a wifi MAC
# must never judge a BLE address), so resolving a proxy through it would find
# nothing at all -- silently, with every proxy reading as having no telemetry.
# device_index therefore keeps two indexes; these check the coordinator asks
# each of them the right question.

PROXY = "D8:3B:DA:11:22:35"
PERIPHERAL = "D0:CF:13:0E:C9:2A"


def _telemetry_manager(allocated):
    """A manager fake with one proxy: a scanner, plus optional allocations."""

    class _FakeScanner:
        source = PROXY
        name = "Kitchen proxy"
        connectable = True
        discovered_devices = []

        def time_since_last_detection(self):
            return 1.0

    class _FakeAlloc:
        # `allocated` is bound in __init__, not in the class body: a class
        # body is not a closure over the enclosing function's locals.
        source, slots, free = PROXY, 3, 2

        def __init__(self, addresses):
            self.allocated = list(addresses)

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return [_FakeAlloc(allocated)] if allocated else []

        def async_current_scanners(self):
            return [_FakeScanner()]

    return _FakeMgr()


#: What Home Assistant's ESPHome integration puts in the device registry: the
#: Wi-Fi MAC, deliberately NOT equal to PROXY. On ESP32 the Bluetooth MAC is
#: the base MAC + 2, and `bleak_esphome` uses the Bluetooth MAC as the scanner
#: source when the firmware reports one. Making them differ here is the point:
#: it means every test below fails if proxy resolution ever falls back to
#: matching the source against a device-registry connection.
PROXY_WIFI_MAC = "D8:3B:DA:11:22:33"

#: The record Home Assistant keeps for exactly this: one `bluetooth` config
#: entry per external scanner, keyed by the scanner's own source string.
SCANNER_ENTRY = {"source": PROXY, "source_device_id": "dev_proxy"}


def _telemetry_coordinator(
    monkeypatch,
    *,
    entries,
    states,
    allocated=(),
    extra_devices=(),
    proxy_connection_mac=PROXY_WIFI_MAC,
    scanner_entries=(SCANNER_ENTRY,),
):
    """A coordinator whose one proxy is registered the way ESPHome does it."""
    c = _bare_coordinator()
    c._manager = _telemetry_manager(allocated)
    devices = [
        _FakeDevice(
            "dev_proxy",
            connections={
                (coordinator_module.dr.CONNECTION_NETWORK_MAC, proxy_connection_mac)
            },
        ),
        *extra_devices,
    ]
    c.hass = _wire_registries(
        monkeypatch,
        devices=devices,
        entries_by_device=entries,
        states=states,
        scanner_entries=scanner_entries,
    )
    return c


def _bond_lost_states():
    """States for one proxy reporting SMP counters and an empty bond store."""
    return {
        "sensor.smp": _FakeState("d0cf130ec92a:0"),
        # Reporting zero bonds, which is a reading and not an absence.
        "sensor.bonds": _FakeState(""),
    }


def _bond_lost_coordinator(monkeypatch, states):
    return _telemetry_coordinator(
        monkeypatch,
        entries={
            "dev_proxy": [
                _FakeEntry("sensor.smp", SMP_NAME),
                _FakeEntry("sensor.bonds", BONDS_NAME),
            ]
        },
        states=states,
    )


def test_a_proxy_with_telemetry_entities_raises_bond_lost(monkeypatch):
    """End to end: registry -> reader -> parser -> deltas -> window -> incident."""
    states = _bond_lost_states()
    c = _bond_lost_coordinator(monkeypatch, states)

    # First snapshot baselines the counter; the second sees it move. The
    # window is what the detector reads, and only a delta reaches it.
    c._snapshot()
    states["sensor.smp"] = _FakeState("d0cf130ec92a:3")
    data = c._snapshot()

    # The proxy resolved through its NETWORK MAC and reported.
    assert [t.source for t in data.telemetry] == [PROXY]
    [incident] = [i for i in data.incidents if i.kind is IncidentKind.BOND_LOST]
    assert incident.address == PERIPHERAL
    assert incident.sources == [PROXY]
    assert incident.evidence == "smp"
    # Named from the health snapshot, which is keyed on the canonical source.
    assert incident.detail_params["proxy"] == "Kitchen proxy"
    # The count is what was measured in the window, and the window it was
    # measured over travels with it.
    assert incident.detail_params["count"] == "3"
    assert incident.detail_params["seconds"] == "300"


def test_the_first_snapshot_only_baselines_and_raises_no_bond_lost(monkeypatch):
    """A proxy's counter has been climbing since it booted, possibly for weeks.

    Replaying that history on the first snapshot is exactly the defect this
    detector was rewritten to end -- it is how a device working normally came
    to be reported as needing a re-pair. The first reading establishes a
    baseline and asserts nothing, as it already did for STORM.
    """
    states = _bond_lost_states()
    states["sensor.smp"] = _FakeState("d0cf130ec92a:99")
    c = _bond_lost_coordinator(monkeypatch, states)

    data = c._snapshot()

    assert [t.source for t in data.telemetry] == [PROXY]
    assert [i for i in data.incidents if i.kind is IncidentKind.BOND_LOST] == []


def test_a_proxy_without_the_component_is_absent_from_the_snapshot(monkeypatch):
    c = _telemetry_coordinator(
        monkeypatch,
        entries={"dev_proxy": [_FakeEntry("sensor.uptime", "Uptime")]},
        states={"sensor.uptime": _FakeState("42")},
    )
    data = c._snapshot()
    assert data.telemetry == []
    assert data.incidents == []


def test_forget_proxy_clears_the_counter_baseline(monkeypatch):
    """A retired proxy must not keep a baseline: a replacement reusing the MAC
    would inherit a stranger's counter and replay the gap as a burst."""
    smp = _FakeState("d0cf130ec92a:3")
    c = _telemetry_coordinator(
        monkeypatch,
        entries={"dev_proxy": [_FakeEntry("sensor.smp", SMP_NAME)]},
        states={"sensor.smp": smp},
    )
    c._snapshot()                                    # first reading: baseline
    assert c.storm_window.count(PERIPHERAL) == 0
    smp.state = "d0cf130ec92a:5"
    c._snapshot()
    assert c.storm_window.count(PERIPHERAL) == 2     # two measured failures
    assert c.forget_proxy(PROXY) is True
    smp.state = "d0cf130ec92a:9"
    c._snapshot()
    # Re-baselined at 9 rather than counting 5->9 against a stale baseline.
    assert c.storm_window.count(PERIPHERAL) == 2


def _proxy_that_drops_off(monkeypatch):
    """Two snapshots: the proxy is a registered scanner, then it is not."""
    c = _telemetry_coordinator(
        monkeypatch,
        entries={"dev_proxy": [_FakeEntry("sensor.smp", SMP_NAME)]},
        states={"sensor.smp": _FakeState("")},
    )
    c._snapshot()
    c._manager.async_current_scanners = lambda: []
    return c, c._snapshot()


def test_a_proxy_that_drops_off_is_reported_offline_not_omitted(monkeypatch):
    """`ProxyHealth.online` had one value, so the Online sensor had two states
    -- on and unavailable -- and an automation waiting for `off` never ran.
    The detectors and the sensor already read `online=False`; nothing made one.
    """
    _c, data = _proxy_that_drops_off(monkeypatch)
    [health] = data.proxies_health
    assert (health.source, health.online) == (PROXY, False)
    # It keeps the name its entities were created with, not its MAC.
    assert health.name == "Kitchen proxy"
    # Going offline does not make a connectable proxy a passive scanner; it
    # sees nobody, and that is all that changed.
    assert health.connectable is True
    assert health.device_count == 0


def test_an_offline_proxy_is_not_asked_for_telemetry(monkeypatch):
    """Nobody can ask it anything, so it must not read as *silent* either: the
    diagnostics would send the reader after the telemetry chain for a proxy
    whose real problem is already reported as PROXY_OFFLINE."""
    _c, data = _proxy_that_drops_off(monkeypatch)
    assert data.telemetry == []
    assert [i.kind for i in data.incidents] == [IncidentKind.PROXY_OFFLINE]


def test_an_offline_proxys_age_survives_a_restart(monkeypatch):
    """`last_device_seen` used to read the monotonic gap, which every start of
    Home Assistant resets: a proxy dead since yesterday read "12 s" just after
    a restart. The persisted wall clock knows better, and wins."""
    now = _clock(monkeypatch)
    c = _empty_fleet(monkeypatch, grace_s=90.0)
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 100_000.0)
    c._last_seen_wall = {PROXY: 100_000.0 - 86_400.0}
    c.remember_proxies([(PROXY, "Kitchen proxy")])   # stamped "now", monotonic
    now[0] += 12.0

    [health] = c._snapshot().proxies_health
    assert health.online is False
    assert health.seconds_since_detection == 86_400.0


def test_a_proxy_with_no_stored_age_falls_back_to_this_run(monkeypatch):
    now = _clock(monkeypatch)
    c = _empty_fleet(monkeypatch, grace_s=90.0)
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 100_000.0)
    c.remember_proxies([(PROXY, "Kitchen proxy")])
    c._last_seen_wall = {}
    now[0] += 12.0

    [health] = c._snapshot().proxies_health
    assert health.seconds_since_detection == 12.0


def test_a_forgotten_proxy_is_not_reported_offline(monkeypatch):
    c, _data = _proxy_that_drops_off(monkeypatch)
    assert c.forget_proxy(PROXY) is True
    assert c._snapshot().proxies_health == []


def _clock(monkeypatch, start=1000.0):
    """Drive the coordinator's monotonic clock by hand."""
    now = [start]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: now[0])
    return now


def _empty_fleet(monkeypatch, *, grace_s):
    """A coordinator that finds no scanner and no allocation at all."""
    c = _telemetry_coordinator(monkeypatch, entries={}, states={})
    c._manager.async_current_scanners = lambda: []
    c._offline_grace_s = grace_s
    return c


def test_a_proxy_known_from_the_registry_is_offline_if_it_never_shows_up(monkeypatch):
    """The README's "remembered for good" lasted until the next restart, and an
    options edit is a restart: a dead proxy's incident was one click from gone.
    """
    now = _clock(monkeypatch)
    c = _empty_fleet(monkeypatch, grace_s=90.0)
    c.remember_proxies([(PROXY, "Kitchen proxy")])

    assert c._snapshot().incidents == []          # inside the grace period
    now[0] += 91.0
    data = c._snapshot()

    assert [i.kind for i in data.incidents] == [IncidentKind.PROXY_OFFLINE]
    assert [(h.name, h.online) for h in data.proxies_health] == [
        ("Kitchen proxy", False)
    ]


def test_remembering_a_proxy_never_ages_one_already_seen(monkeypatch):
    now = _clock(monkeypatch)
    c = _empty_fleet(monkeypatch, grace_s=90.0)
    c._last_online = {PROXY: now[0] - 500.0}
    c._names = {PROXY: "Kitchen proxy"}
    c.remember_proxies([(PROXY, "a stale registry name")])
    assert c._last_online[PROXY] == now[0] - 500.0
    assert c._names[PROXY] == "Kitchen proxy"


def test_the_grace_period_starts_when_home_assistant_has_started(monkeypatch):
    """BlueSight can be set up minutes before an ESPHome proxy reconnects.
    Counting that wait against the proxy would raise an offline alert on
    every restart of a large install."""
    now = _clock(monkeypatch)
    c = _empty_fleet(monkeypatch, grace_s=90.0)
    c.remember_proxies([(PROXY, "Kitchen proxy")])
    now[0] += 300.0                                # a slow startup
    c.restart_offline_clock()
    assert c._snapshot().incidents == []
    now[0] += 91.0
    assert [i.kind for i in c._snapshot().incidents] == [IncidentKind.PROXY_OFFLINE]


def test_only_a_proxy_that_is_gone_may_be_retired(monkeypatch):
    """Deleting the device of a proxy that is still a registered scanner would
    orphan entities that are reporting, and the next reload would recreate the
    device anyway. A retired one is forgotten along with its device."""
    c = _telemetry_coordinator(monkeypatch, entries={}, states={})
    c.data = c._snapshot()
    assert c.retire_proxy(PROXY.lower()) is False      # online: refused
    assert c.tracked_sources == {PROXY}

    c._manager.async_current_scanners = lambda: []
    c.data = c._snapshot()
    assert c.retire_proxy(PROXY.lower()) is True
    assert c.tracked_sources == set()


def test_a_proxy_bluesight_never_tracked_may_be_retired(monkeypatch):
    """A device left over from a proxy long gone: nothing to forget, and no
    reason to keep the user from deleting it."""
    c = _empty_fleet(monkeypatch, grace_s=0.0)
    c.data = c._snapshot()
    assert c.retire_proxy(PROXY) is True


def _released_dead_device(monkeypatch, *, proxy_entries, proxy_states):
    """Two snapshots: a dead device holds a slot on the proxy, then releases it.

    ``allocated`` is a list the manager fake re-reads on every call, so
    clearing it between the snapshots is the release.
    """
    allocated = [PERIPHERAL]
    c = _telemetry_coordinator(
        monkeypatch,
        entries={
            "dev_proxy": proxy_entries,
            "dev_madoka": [_FakeEntry("climate.madoka")],
        },
        states={**proxy_states, "climate.madoka": _FakeState("unavailable")},
        allocated=allocated,
        extra_devices=[
            _FakeDevice("dev_madoka", identifiers={("daikin_madoka", PERIPHERAL)})
        ],
    )
    c._snapshot()
    allocated.clear()
    c._snapshot()
    return c


def test_a_release_is_still_inferred_on_a_proxy_without_smp_counters(monkeypatch):
    """The control for the test below: same release, no firmware to measure it."""
    c = _released_dead_device(
        monkeypatch,
        proxy_entries=[_FakeEntry("sensor.uptime", "Uptime")],
        proxy_states={"sensor.uptime": _FakeState("42")},
    )
    assert c.storm_window.count(PERIPHERAL) == 1


def test_a_release_is_not_inferred_on_a_proxy_that_counts_smp_failures(monkeypatch):
    """Evidence is replaced per proxy, as the README and the design both say.

    The firmware's counter did not move, so nothing failed to pair. Inferring a
    failure from the release anyway is what made a flashed proxy count each
    real failure twice into one window with one threshold.
    """
    c = _released_dead_device(
        monkeypatch,
        proxy_entries=[_FakeEntry("sensor.smp", SMP_NAME)],
        proxy_states={"sensor.smp": _FakeState("d0cf130ec92a:4")},
    )
    assert c.storm_window.count(PERIPHERAL) == 0


def _idle_slot_data(monkeypatch, *, entity_state=None, allocated=(PERIPHERAL,)):
    """A snapshot where the firmware reports a 600s-idle slot (threshold 300).

    ``entity_state`` None means Home Assistant has no device for the address at
    all -- the unmanaged case detect_idle_slots exists to cover.
    """
    extra_devices = []
    entries = {"dev_proxy": [_FakeEntry("sensor.slots", SLOTS_NAME)]}
    states = {"sensor.slots": _FakeState("d0cf130ec92a:600")}
    if entity_state is not None:
        extra_devices = [
            _FakeDevice("dev_madoka", identifiers={("daikin_madoka", PERIPHERAL)})
        ]
        entries["dev_madoka"] = [_FakeEntry("climate.madoka")]
        states["climate.madoka"] = _FakeState(entity_state)
    c = _telemetry_coordinator(
        monkeypatch,
        entries=entries,
        states=states,
        allocated=allocated,
        extra_devices=extra_devices,
    )
    return c._snapshot()


def _ghosts(data):
    return [i for i in data.incidents if i.kind is IncidentKind.GHOST_SLOT]


def test_an_unmanaged_idle_slot_is_still_flagged(monkeypatch):
    """managed_addresses must not stand the detector down everywhere.

    Passing set(availability) -- every allocated address, unmanaged ones
    included -- would silently disable exactly this case, and nothing would
    look wrong.
    """
    [ghost] = _ghosts(_idle_slot_data(monkeypatch))
    assert (ghost.address, ghost.sources, ghost.evidence) == (PERIPHERAL, [PROXY], "smp")


def test_a_connection_that_is_not_a_home_assistant_slot_is_not_flagged(monkeypatch):
    """The `ble_client:` case, end to end, on the shape of the user's own node.

    `allocated=()` with no registry device: the firmware reports a connection
    idle for 600 s whose peer Home Assistant has never heard of, and
    habluetooth holds no slot for it. That is an ESPHome `ble_client:` link --
    a Madoka pairing responder on `atomesalon`, say -- doing exactly its job.
    It draws on the node's `max_connections` pool, not on the slots the proxy
    advertises, so `GHOST_SLOT` would be a true measurement under a false
    frame: its remedy says restart the proxy to free the slot, and the restart
    would free no slot Home Assistant was waiting on.
    """
    assert _ghosts(_idle_slot_data(monkeypatch, allocated=())) == []


def test_a_managed_idle_slot_is_reported_once_not_twice(monkeypatch):
    """Both detectors raise GHOST_SLOT for this address from this proxy, so a
    slot judged by both would produce two incidents identical under
    Incident.key: one fault drawn twice, one clearance counted as two."""
    [ghost] = _ghosts(_idle_slot_data(monkeypatch, entity_state="unavailable"))
    # The entity verdict won, as the more semantic of the two.
    assert ghost.evidence == "heuristic"


def test_a_managed_device_judged_alive_is_not_flagged_idle(monkeypatch):
    """A working thermostat whose climate entity is 'off' holds its connection
    quietly. Home Assistant can judge it and says it is fine; the firmware's
    idle timer must not overrule that."""
    assert _ghosts(_idle_slot_data(monkeypatch, entity_state="off")) == []


def test_a_registry_known_address_is_not_flagged_from_a_stale_reading(monkeypatch):
    """allocated=(): habluetooth does not list the address, so it is absent
    from availability. Deriving "managed" from availability's keys would call
    this address unmanaged and flag a device Home Assistant judges alive -- the
    ordinary cause being a firmware text sensor that has not published since
    the disconnect. The index, not the allocation list, is the authority on
    what Home Assistant can judge."""
    assert _ghosts(_idle_slot_data(monkeypatch, entity_state="off", allocated=())) == []


def _smp_only(states_value="d0cf130ec92a:3", **kwargs):
    """A proxy publishing just the SMP counter; enough to prove it resolved."""
    return dict(
        entries={"dev_proxy": [_FakeEntry("sensor.smp", SMP_NAME)]},
        states={"sensor.smp": _FakeState(states_value)},
        **kwargs,
    )


def test_a_proxy_resolves_through_home_assistants_scanner_record(monkeypatch):
    """The Bluetooth MAC habluetooth reports as `source` is in no device
    registry connection -- the ESPHome integration registers the Wi-Fi MAC.
    Resolution therefore goes through the `bluetooth` integration's own
    per-scanner config entry, which is keyed by that same source string."""
    c = _telemetry_coordinator(monkeypatch, **_smp_only())
    assert [t.source for t in c._snapshot().telemetry] == [PROXY]


def test_without_that_record_the_wifi_mac_cannot_stand_in_for_it(monkeypatch):
    """The failure this guards against is silent: no crash, no warning, just
    every proxy reading as having no telemetry."""
    c = _telemetry_coordinator(monkeypatch, **_smp_only(scanner_entries=()))
    assert c._snapshot().telemetry == []


def test_a_legacy_proxy_is_still_resolved_by_its_network_mac(monkeypatch):
    """Firmware too old to report a Bluetooth MAC makes `bleak_esphome` fall
    back to the Wi-Fi MAC as the scanner source, and an older Home Assistant
    may have no `source_device_id` on the entry. MAC correlation still covers
    that pair, which is why it is kept as the fallback."""
    c = _telemetry_coordinator(
        monkeypatch, **_smp_only(scanner_entries=(), proxy_connection_mac=PROXY)
    )
    assert [t.source for t in c._snapshot().telemetry] == [PROXY]


def test_an_unreadable_config_entry_list_falls_back_instead_of_degrading(monkeypatch):
    """Losing this record costs telemetry, not ghost detection, so it must not
    raise and must not flag the availability signal as degraded."""
    c = _telemetry_coordinator(
        monkeypatch, **_smp_only(proxy_connection_mac=PROXY)
    )

    def _boom(domain=None):
        raise RuntimeError("config entries not loaded")

    c.hass.config_entries.async_entries = _boom
    assert [t.source for t in c._snapshot().telemetry] == [PROXY]
    assert c._availability_degraded is False


# --- naming the devices that hold the slots ---------------------------------
#
# The resolution is done here, in Python, and never in the card: the peripheral
# index settles which registry evidence may speak for a BLE address, and
# reimplementing that rule in JavaScript would be a correctness risk for no
# benefit.

SALON = "1C:54:9E:8E:1D:2C"
UNKNOWN = "C3:EB:49:65:67:55"


class _AllocOnly:
    """A manager that reports one saturated proxy and no scanners."""

    def __init__(self, source, slots, free, allocated):
        self._alloc = type(
            "_A",
            (),
            {"source": source, "slots": slots, "free": free, "allocated": allocated},
        )()

    def async_current_allocations(self, source=None):
        return [self._alloc]

    def async_current_scanners(self):
        return []


def _saturated_proxy_coordinator(monkeypatch, devices, entries_by_device, states):
    c = _bare_coordinator()
    c._manager = _AllocOnly("D8:3B:DA:11:22:33", 3, 1, [UNKNOWN, SALON])
    c.hass = _wire_registries(
        monkeypatch,
        devices=devices,
        entries_by_device=entries_by_device,
        states=states,
    )
    return c


def test_snapshot_names_the_device_holding_each_slot(monkeypatch):
    """The whole feature, end to end through the shell: a saturated proxy whose
    slots are named, and the one address the registry cannot account for left
    as a raw MAC for the card to mark."""
    c = _saturated_proxy_coordinator(
        monkeypatch,
        devices=[
            _FakeDevice(
                "dev_salon",
                identifiers={("daikin_madoka", SALON)},
                name="Madoka BRC1H",
                name_by_user="Madoka salon",
            )
        ],
        entries_by_device={"dev_salon": [_FakeEntry("climate.salon")]},
        states={"climate.salon": _FakeState("off")},
    )
    assert c._snapshot().proxies[0].allocated_devices == [
        {"address": UNKNOWN, "name": "", "device_id": None, "path": None, "history": None, "usual": None},
        {"address": SALON, "name": "Madoka salon", "device_id": "dev_salon", "path": None, "history": None, "usual": None},
    ]


def test_a_slot_named_through_a_wifi_mac_is_not_named_at_all(monkeypatch):
    """The asymmetry the peripheral index exists for, applied to naming.

    A network MAC is not evidence about a BLE peripheral. If it were allowed
    to name one, an allocated BLE address colliding with some device's Wi-Fi
    MAC would be labelled with that device's name -- a confident lie, which is
    worse here than the raw MAC the card would otherwise show.
    """
    c = _saturated_proxy_coordinator(
        monkeypatch,
        devices=[
            _FakeDevice(
                "dev_router",
                connections={(coordinator_module.dr.CONNECTION_NETWORK_MAC, UNKNOWN)},
                name="Some router",
            )
        ],
        entries_by_device={},
        states={},
    )
    named = c._snapshot().proxies[0].allocated_devices
    assert named[0] == {"address": UNKNOWN, "name": "", "device_id": None, "path": None, "history": None, "usual": None}


def test_naming_walks_the_device_registry_once_per_snapshot(monkeypatch):
    """Naming is one more lookup in an index that is already built, not a
    registry scan per allocated address."""
    c = _saturated_proxy_coordinator(
        monkeypatch,
        devices=[
            _FakeDevice("dev_salon", identifiers={("daikin_madoka", SALON)}, name="Salon")
        ],
        entries_by_device={},
        states={},
    )
    fetched = coordinator_module.dr.async_get
    calls = []

    def _counted(hass):
        calls.append(hass)
        return fetched(hass)

    monkeypatch.setattr(coordinator_module.dr, "async_get", _counted)
    c._snapshot()
    assert len(calls) == 1


def test_a_broken_registry_costs_the_names_and_nothing_else(monkeypatch):
    """`_build_device_index` fails toward empty indexes. Every slot then reads
    as unresolved -- honest, since nothing could be looked up -- and the slot
    counts, which come from habluetooth, are untouched."""
    c = _saturated_proxy_coordinator(monkeypatch, devices=[], entries_by_device={}, states={})
    c._build_device_index = lambda: DeviceIndex({}, {})

    proxy = c._snapshot().proxies[0]
    assert proxy.used == 2
    assert proxy.allocated == [UNKNOWN, SALON]
    assert [e["name"] for e in proxy.allocated_devices] == ["", ""]


# --- naming a proxy the way its user named it -------------------------------
#
# CI-only, because it is exactly the Home-Assistant-shaped half: reading the
# device registry through `dr.async_get(hass)`. The rule itself is pure and
# covered by `test_device_index` and `test_proxy_display_name`.


def test_a_renamed_proxy_device_is_read_back_off_the_registry(monkeypatch):
    """BlueSight registers its own device per proxy, `(DOMAIN, source)`, and
    that is the device the user renames -- the proxy's sensors and the card
    take their friendly name from it."""
    c = _bare_coordinator()
    c.hass = _wire_registries(
        monkeypatch,
        devices=[
            _FakeDevice(
                "dev_bs_proxy",
                identifiers={(coordinator_module.DOMAIN, "D0:CF:13:0F:05:5A")},
                name="atomebuanderie (D0:CF:13:0F:05:5A)",
                name_by_user="Proxy Buanderie",
            )
        ],
        entries_by_device={},
        states={},
    )
    index = c._build_device_index()
    assert index.proxy_user_names == {"D0:CF:13:0F:05:5A": "Proxy Buanderie"}


def test_display_names_prefer_the_rename_but_device_creation_does_not(monkeypatch):
    """The whole design in one assertion pair. `_display_names_for` feeds
    incident text; `_name_for` feeds `DeviceInfo`, and must keep answering
    habluetooth's name or the rename would be written into the device's own
    `name` field and could never be cleared."""
    c = _bare_coordinator()
    c._names = {"D0:CF:13:0F:05:5A": "atomebuanderie (D0:CF:13:0F:05:5A)"}
    index = DeviceIndex({}, {}, {}, {"D0:CF:13:0F:05:5A": "Proxy Buanderie"})
    assert c._display_names_for(index) == {"D0:CF:13:0F:05:5A": "Proxy Buanderie"}
    assert c._name_for("D0:CF:13:0F:05:5A") == "atomebuanderie (D0:CF:13:0F:05:5A)"


def test_display_names_fall_back_to_the_scanner_name(monkeypatch):
    c = _bare_coordinator()
    c._names = {"AA:BB:CC:DD:EE:FF": "Kitchen proxy"}
    assert c._display_names_for(DeviceIndex({}, {})) == {
        "AA:BB:CC:DD:EE:FF": "Kitchen proxy"
    }


def test_a_broken_registry_costs_the_rename_and_nothing_else(monkeypatch):
    """`_build_device_index` fails toward empty indexes; the proxy then reads
    under the name habluetooth gave it, which is where it started."""
    c = _bare_coordinator()
    c._names = {"AA:BB:CC:DD:EE:FF": "Kitchen proxy"}

    def _boom(_hass):
        raise RuntimeError("registry not loaded")

    monkeypatch.setattr(coordinator_module.dr, "async_get", _boom)
    c.hass = object()
    c._availability_degraded = False
    assert c._display_names_for(c._build_device_index()) == {
        "AA:BB:CC:DD:EE:FF": "Kitchen proxy"
    }


# --- the route each connection took ----------------------------------------


class _HeardDevice:
    """What `manager.async_scanner_devices_by_address` yields, per scanner."""

    def __init__(self, source, rssi):
        self.scanner = type("_S", (), {"source": source})()
        self.advertisement = type("_A", (), {"rssi": rssi})()


def test_a_slots_route_is_read_as_it_appears_and_published(monkeypatch):
    """Through the shell: habluetooth is asked once, when the slot shows up, and
    the answer rides on the slot's `allocated_devices` entry under the name the
    user gave the proxy that heard the device better."""
    near = "D0:CF:13:0E:C9:2A"
    c = _telemetry_coordinator(
        monkeypatch, entries={}, states={}, allocated=[PERIPHERAL]
    )
    c._names = {near: "Proxy Salon"}
    asked = []

    def _heard(address, connectable):
        asked.append(address)
        return [_HeardDevice(PROXY, -82), _HeardDevice(near, -54)]

    c._manager.async_scanner_devices_by_address = _heard

    [entry] = c._snapshot().proxies[0].allocated_devices
    assert entry["path"] == {
        "rssi": -82,
        "quality": "fair",
        "stronger_source": near,
        "stronger_name": "Proxy Salon",
        "stronger_rssi": -54,
        "stronger_was_full": False,
    }

    # By the next snapshot the device is connected and silent; the route stays.
    c._manager.async_scanner_devices_by_address = lambda a, connectable: []
    assert c._snapshot().proxies[0].allocated_devices[0]["path"]["rssi"] == -82
    assert asked == [PERIPHERAL]


# --- each device's day at the connection layer ------------------------------


def test_a_slot_held_at_startup_has_no_history_and_a_new_one_does(monkeypatch):
    """Through the shell: the first snapshot is a baseline, so a slot that was
    already held is not a connection; one that appears afterwards is."""
    c = _telemetry_coordinator(monkeypatch, entries={}, states={}, allocated=[])
    c._history = ConnectionHistory(86400.0, lambda: 0.0)
    assert c._snapshot().proxies == []

    c._manager = _telemetry_manager([PERIPHERAL])
    [entry] = c._snapshot().proxies[0].allocated_devices
    assert entry["history"] == {"connections": 1, "proxy_changes": 0}
    assert c.connection_history.for_address(PERIPHERAL).proxies == (PROXY,)


# --- the day so far, across a restart ---------------------------------------


def test_the_windows_are_written_with_the_store(monkeypatch):
    import json

    _clock(monkeypatch)
    c = _telemetry_coordinator(
        monkeypatch, entries={}, states={}, allocated=[PERIPHERAL]
    )
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 7_000.0)
    c._snapshot()
    assert c._store.saved is not None       # a write was asked for
    # The real store calls the payload function when it writes, which is after
    # the snapshot has created the windows; the fake calls it at the ask. So the
    # payload is read here, as the real store would read it.
    saved = c._store_payload()
    assert saved["saved_at"] == 7_000.0
    assert set(saved["saturation"]) == {PROXY}
    assert {"observed_s", "events", "before"} <= set(saved["history"])
    json.dumps(saved)                       # the store takes plain JSON only


def test_a_restart_keeps_the_day_so_far(monkeypatch):
    """Home Assistant restarts several times a week. Counts and saturation that
    start from zero each time are not a day's, and a Repair that needs twelve
    watched hours would never be reached."""
    import json

    now = _clock(monkeypatch, start=1_000.0)
    wall = {"t": 50_000.0}
    monkeypatch.setattr(coordinator_module.time, "time", lambda: wall["t"])
    old = _telemetry_coordinator(monkeypatch, entries={}, states={}, allocated=[])
    old._snapshot()                          # baseline
    now[0] += 600
    old._manager = _telemetry_manager([PERIPHERAL])
    old._snapshot()                          # one connection
    now[0] += 3_000
    old._snapshot()
    saved = json.loads(json.dumps(old._store_payload()))

    # A new process: a monotonic clock that starts over, 120 s later by the wall.
    now[0] = 5.0
    wall["t"] += 120.0
    new = _telemetry_coordinator(
        monkeypatch, entries={}, states={}, allocated=[PERIPHERAL]
    )
    new._store = _FakeStore(saved)
    asyncio.run(new._async_load_last_seen())

    assert new.connection_history.for_address(PERIPHERAL).connections == 1
    assert new.connection_history.observed_s() == 3_600.0
    assert new.saturation_for(PROXY).observed_s() == 3_000.0

    # The slot held when it comes back is a baseline, not a new connection.
    new._snapshot()
    assert new.connection_history.for_address(PERIPHERAL).connections == 1


def test_a_file_from_before_the_windows_were_saved_restores_nothing():
    c = _bare_coordinator()
    c._store = _FakeStore({"last_seen": {PROXY: 5.0}})
    asyncio.run(c._async_load_last_seen())
    assert c._last_seen_wall == {PROXY: 5.0}
    assert c._saturation == {}
    assert c.connection_history.observed_s() == 0.0


def test_a_corrupt_history_costs_the_history_and_nothing_else():
    """The last-seen map and the windows are read apart: a file whose map is
    fine and whose history is not must keep the one and lose the other."""
    c = _bare_coordinator()
    c._store = _FakeStore(
        {
            "saved_at": 1.0,
            "last_seen": {PROXY: 5.0},
            "history": {"observed_s": "soon", "events": {}, "before": {}},
            "saturation": {PROXY: {"observed_s": 1.0, "transitions": [["x", True]]}},
        }
    )
    asyncio.run(c._async_load_last_seen())
    assert c._last_seen_wall == {PROXY: 5.0}
    assert c._saturation == {}
    assert c.connection_history.observed_s() == 0.0
    assert c.connection_history.all() == {}


def test_a_clock_that_jumped_backwards_counts_as_no_downtime(monkeypatch):
    now = _clock(monkeypatch, start=1_000.0)
    wall = {"t": 50_000.0}
    monkeypatch.setattr(coordinator_module.time, "time", lambda: wall["t"])
    old = _telemetry_coordinator(monkeypatch, entries={}, states={}, allocated=[])
    old._snapshot()
    now[0] += 600
    old._snapshot()
    saved = old._store_payload()

    now[0] = 5.0
    wall["t"] -= 3_600.0                     # the wall clock went back an hour
    new = _telemetry_coordinator(monkeypatch, entries={}, states={}, allocated=[])
    new._store = _FakeStore(saved)
    asyncio.run(new._async_load_last_seen())
    assert new.connection_history.observed_s() == 600.0


# --- a device away from its usual proxy --------------------------------------

USUAL = "D0:CF:13:0E:C9:2A"
_DAY = 86_400.0


def _away(monkeypatch, *, usual_online=True):
    """A device held by USUAL for two days, then by PROXY for ten minutes."""
    now = _clock(monkeypatch)
    c = _telemetry_coordinator(
        monkeypatch, entries={}, states={}, allocated=[PERIPHERAL]
    )
    c._names = {USUAL: "Proxy Salon"}
    c._usual_proxy.update([(USUAL, PERIPHERAL)])
    now[0] += 2 * _DAY
    c._usual_proxy.update([(USUAL, PERIPHERAL)])
    if usual_online:
        [scanner] = c._manager.async_current_scanners()
        other = type(scanner)()
        other.source = USUAL
        c._manager.async_current_scanners = lambda: [scanner, other]
    c._snapshot()
    now[0] += 600
    return c, now


def _published(c):
    [entry] = c._snapshot().proxies[0].allocated_devices
    return entry["usual"]


def test_a_device_away_from_its_usual_proxy_says_which_one(monkeypatch):
    c, _now = _away(monkeypatch)
    usual = _published(c)
    assert usual["source"] == USUAL
    assert usual["key_missing"] is False
    assert usual["name"]


def test_an_offline_usual_proxy_is_not_named(monkeypatch):
    """With it gone, being elsewhere is the fleet working as it should."""
    c, _now = _away(monkeypatch, usual_online=False)
    assert _published(c) is None


def test_a_missing_key_is_said_only_on_evidence(monkeypatch):
    c, _now = _away(monkeypatch)
    proxies = [ProxySlots(PROXY, "Kitchen", 3, 2, [PERIPHERAL])]
    health = [ProxyHealth(USUAL, "Salon", True, True, 1.0, 0)]

    def missing(*telemetry):
        [proxy] = c._with_usual(proxies, health, list(telemetry), {})
        return proxy.usuals[PERIPHERAL]["key_missing"]

    here = ProxyTelemetry(PROXY, bonds={PERIPHERAL})
    assert missing(here, ProxyTelemetry(USUAL, bonds=set())) is True
    assert missing(here, ProxyTelemetry(USUAL, bonds={PERIPHERAL})) is False
    assert missing(here) is False                       # no list published
    assert missing(ProxyTelemetry(USUAL, bonds=set())) is False


def test_the_usual_proxy_survives_a_restart_and_a_retirement_ends_it(monkeypatch):
    import json

    c, now = _away(monkeypatch)
    saved = json.loads(json.dumps(c._store_payload()))
    now[0] = 5.0
    new = _bare_coordinator()
    new._store = _FakeStore(saved)
    asyncio.run(new._async_load_last_seen())
    assert new.usual_proxy.usual(PERIPHERAL) == USUAL
    new.forget_proxy(USUAL)
    assert new.usual_proxy.usual(PERIPHERAL) is None


# --- the clock the retirement Repair reads ---------------------------------


def test_the_last_seen_map_is_read_back_at_setup():
    c = _bare_coordinator()
    c._store = _FakeStore({"last_seen": {PROXY.lower(): 1_000.0}})
    asyncio.run(c._async_load_last_seen())
    assert c._last_seen_wall == {PROXY: 1_000.0}


def test_a_corrupt_store_costs_the_memory_and_nothing_else():
    """Setup must not fail over a file the Repair alone depends on."""
    c = _bare_coordinator()
    c._store = _FakeStore({"last_seen": {PROXY: "yesterday"}})
    asyncio.run(c._async_load_last_seen())
    assert c._last_seen_wall == {}


def test_how_long_each_proxy_has_been_gone_is_measured_in_wall_clock(monkeypatch):
    c = _bare_coordinator()
    c._last_seen_wall = {PROXY: 500.0}
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 4_100.0)
    assert c.offline_seconds() == {PROXY: 3_600.0}


def test_a_clock_that_jumped_backwards_reads_as_zero(monkeypatch):
    """Wall time is the only clock that survives a restart, and it can move.
    A negative age would read as "seen in the future", not as "long gone"."""
    c = _bare_coordinator()
    c._last_seen_wall = {PROXY: 9_000.0}
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 1_000.0)
    assert c.offline_seconds() == {PROXY: 0.0}


def test_a_remembered_proxy_keeps_what_the_store_knew(monkeypatch):
    """The registry says a proxy exists; the store says since when it has been
    missing. Stamping it now would restart the Repair's clock at every boot,
    which is the whole defect this map exists to fix."""
    c = _bare_coordinator()
    c._last_seen_wall = {PROXY: 500.0}
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 9_000.0)
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: 10.0)
    c.remember_proxies([(PROXY, "Kitchen"), (PERIPHERAL, "Other")])
    assert c._last_seen_wall[PROXY] == 500.0
    # One the store had never heard of starts its clock here: late, not wrong.
    assert c._last_seen_wall[PERIPHERAL] == 9_000.0


def test_forgetting_a_proxy_forgets_when_it_was_last_seen():
    c = _bare_coordinator()
    c._last_online = {PROXY: 0.0}
    c._last_seen_wall = {PROXY: 500.0}
    assert c.forget_proxy(PROXY.lower()) is True
    assert c._last_seen_wall == {}
    assert c._store.saved["last_seen"] == {}


def test_the_map_is_written_back_when_a_proxy_is_seen(monkeypatch):
    c = _telemetry_coordinator(monkeypatch, entries={}, states={})
    monkeypatch.setattr(coordinator_module.time, "time", lambda: 7_000.0)
    c._snapshot()
    assert c._store.saved["last_seen"] == {PROXY: 7_000.0}


def test_the_map_is_not_asked_to_be_written_on_every_snapshot(monkeypatch):
    """Home Assistant's ``async_delay_save`` pushes its own timer back on every
    call. Asked again at each 30 s snapshot with a 300 s delay, the write would
    never land while the loop runs, only at shutdown -- which is the one moment
    a hard power cut does not offer. So the *asks* are what is spaced out, and
    each one is immediate."""
    c = _telemetry_coordinator(monkeypatch, entries={}, states={})
    clock = {"t": 1_000.0}
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock["t"])
    c._snapshot()
    assert len(c._store.delays) == 1
    assert c._store.delays == [0]          # immediate: the spacing is upstream
    clock["t"] += coordinator_module._STORE_SAVE_INTERVAL_S - 1
    c._snapshot()
    assert len(c._store.delays) == 1       # still inside the window
    clock["t"] += 2
    c._snapshot()
    assert len(c._store.delays) == 2


def test_forgetting_a_proxy_is_written_out_at_once(monkeypatch):
    """Retiring a proxy must not sit in memory behind the spacing window: the
    user asked for it to be gone, and a restart in the next five minutes would
    bring it back."""
    c = _telemetry_coordinator(monkeypatch, entries={}, states={})
    clock = {"t": 1_000.0}
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock["t"])
    c._snapshot()
    asked = len(c._store.delays)
    assert c.forget_proxy(PROXY) is True
    assert len(c._store.delays) == asked + 1


# --- the store is written when BlueSight stops, not only every five minutes --


def _coordinator_five_seconds_after_a_save(monkeypatch) -> BlueSightCoordinator:
    c = _bare_coordinator()
    c._adapter = _FakeAdapter()
    c._scanner_adapter = _FakeAdapter()
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: 1000.0)
    c._last_save_at = 995.0  # well inside the five-minute interval
    c._last_seen_wall = {"D0:CF:13:0F:05:5A": 1_700_000_000.0}
    return c


def test_a_reload_writes_the_store_before_the_coordinator_goes(monkeypatch):
    """An options edit reloads the entry, and the next coordinator reads the
    file: whatever was learnt since the last spaced write was simply gone."""
    c = _coordinator_five_seconds_after_a_save(monkeypatch)

    async def _parent_shutdown(self) -> None:
        return None

    monkeypatch.setattr(
        coordinator_module.DataUpdateCoordinator, "async_shutdown", _parent_shutdown
    )

    asyncio.run(c.async_shutdown())

    assert c._store.written["last_seen"] == {"D0:CF:13:0F:05:5A": 1_700_000_000.0}
    assert "history" in c._store.written


def test_a_store_that_cannot_be_written_does_not_block_the_unload(monkeypatch, caplog):
    c = _coordinator_five_seconds_after_a_save(monkeypatch)

    async def _parent_shutdown(self) -> None:
        return None

    async def _full_disk(data) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(
        coordinator_module.DataUpdateCoordinator, "async_shutdown", _parent_shutdown
    )
    c._store.async_save = _full_disk

    asyncio.run(c.async_shutdown())

    assert c._adapter.stopped is True
    assert "No space left on device" in caplog.text


def test_home_assistant_stopping_asks_for_a_write_whatever_the_interval(monkeypatch):
    """Nothing unloads an entry when Home Assistant stops, so a clean restart
    lost up to five minutes of history, saturation and last-seen times, the
    same as a power cut."""
    c = _coordinator_five_seconds_after_a_save(monkeypatch)

    c.async_save_before_stop()

    assert c._store.saved["last_seen"] == {"D0:CF:13:0F:05:5A": 1_700_000_000.0}


def _one_proxy_coordinator(monkeypatch, builds: list[int]):
    c = _bare_coordinator()

    class _FakeAlloc:
        source, slots, free, allocated = "AA", 3, 3, []

    class _FakeMgr:
        def async_current_allocations(self, source=None):
            return [_FakeAlloc()]

        def async_current_scanners(self):
            return []

    def _index():
        builds.append(1)
        return DeviceIndex({}, {"AA": "dev_proxy"})

    c._manager = _FakeMgr()
    c.hass = object()
    c._build_device_index = _index
    monkeypatch.setattr(coordinator_module.er, "async_get", lambda hass: None)
    return c


def test_a_lookup_from_the_snapshot_does_not_index_the_registry_again(monkeypatch):
    """Publishing the incidents asks which device a proxy is, per incident and
    more than once. The snapshot that precedes it has just indexed the whole
    registry; doing it again for each question is the cost that grows with the
    number of open incidents."""
    builds: list[int] = []
    c = _one_proxy_coordinator(monkeypatch, builds)

    c._snapshot()
    assert len(builds) == 1

    answers = [c.proxy_device_id_for("AA", from_snapshot=True) for _ in range(5)]
    assert answers == ["dev_proxy"] * 5
    assert len(builds) == 1

    # A click is not a snapshot: it reads the registry as it is now.
    assert c.proxy_device_id_for("AA") == "dev_proxy"
    assert len(builds) == 2


def test_a_lookup_from_the_snapshot_before_any_snapshot_reads_the_registry(monkeypatch):
    builds: list[int] = []
    c = _one_proxy_coordinator(monkeypatch, builds)

    assert c.proxy_device_id_for("AA", from_snapshot=True) == "dev_proxy"
    assert len(builds) == 1
