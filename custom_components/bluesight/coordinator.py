"""Thin DataUpdateCoordinator shell for BlueSight.

All the interesting correlation logic lives in the pure, HA-free
:mod:`.coordinator_data` module (and the detectors it drives), which is
fully unit-tested under plain pytest. This shell only wires the habluetooth
push/poll surface to that pure function and hands the result to Home
Assistant. Keep it deliberately minimal.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from dataclasses import replace
from datetime import timedelta
from math import inf
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import adapter, proxy_actions
from .action_ledger import ActionLedger
from .adapter import (
    ScannerAdapter,
    SlotAdapter,
    current_proxy_health,
    current_proxy_slots,
    current_signal_by_proxy,
)
from .availability import is_device_alive
from .const import (
    CONNECTION_HISTORY_WINDOW_S,
    DEFAULT_BOND_THRESHOLD,
    DEFAULT_IDLE_SLOT_THRESHOLD_S,
    DEFAULT_OFFLINE_GRACE_S,
    DEFAULT_REBOOT_THRESHOLD,
    DEFAULT_REBOOT_WINDOW_S,
    DEFAULT_STALLED_THRESHOLD_S,
    DOMAIN,
    SATURATION_WINDOW_S,
)
from .coordinator_data import BlueSightData, build_triage_data
from .device_index import (
    DeviceIndex,
    build_device_index,
    build_proxy_index,
    registry_devices,
    resolve_proxy_names,
)
from .history import ConnectionHistory, history_attributes
from .model import DeviceRef, ProxyHealth, ProxySlots, normalize_address
from .pairing_keys import pairing_keys
from .path import PathTracker, path_attributes
from .rendering import Catalogue
from .saturation import SaturationWindow
from .storm_signal import ReleaseTracker
from .telemetry import CounterDeltas, ProxyTelemetry
from .telemetry_reader import read_fleet_telemetry
from .usual_proxy import UsualProxyTracker
from .window import FailureWindow

_LOGGER = logging.getLogger(__name__)

# Availability-lookup failures we treat as "signal temporarily unavailable"
# rather than crashing the coordinator: the device/entity registries not yet
# loaded / torn down (RuntimeError, KeyError, AttributeError) or an API
# signature drift (TypeError). Anything outside this set is a genuine bug and
# is allowed to surface instead of being silently swallowed.
_AVAILABILITY_ERRORS = (RuntimeError, KeyError, AttributeError, TypeError)

# Home Assistant's own record of which device provides which Bluetooth scanner.
# The `bluetooth` integration creates one config entry per external scanner and
# stores the scanner's `source` string alongside the `source_device_id` of the
# device providing it. Literals rather than an import: these live in
# `homeassistant.components.bluetooth.const`, which is that integration's
# private module, and a missing key here costs nothing -- the proxy simply
# falls through to MAC correlation. `bluetooth` is already a manifest
# dependency, so the entries are there to read.
_BLUETOOTH_DOMAIN = "bluetooth"
_CONF_SOURCE = "source"
_CONF_SOURCE_DEVICE_ID = "source_device_id"

# How long a push waits for the rest of its burst. habluetooth pushes once per
# allocation change, a proxy reconnecting its devices changes several in a row,
# and every snapshot walks the whole device registry. A quarter of a second is
# invisible on a diagnostic card and turns that burst into one walk.
_PUSH_SETTLE_S = 0.25

# Where the wall-clock "last seen online" map is kept, and how rarely it is
# written. The map only decides whether the retirement Repair may be asked, so
# a few lost minutes after a hard power cut cost nothing, and a 24/7 loop must
# not write to disk on every snapshot.
#
# The same file now carries the day's connection history and saturation windows
# (see `_store_payload`): they are in memory, and Home Assistant restarts several
# times a week. Their cost is the same few lost minutes, so they ride on the
# same spaced writes rather than getting a second file.
#
# This spaces out the *asks* rather than leaning on `async_delay_save`'s own
# delay, because that delay is not a debounce: every call pushes the pending
# timer back. Asked again at each snapshot it would never fire while the loop
# runs, and the map would reach the disk only through the final-write listener
# at shutdown -- the one moment a hard power cut does not offer.
_STORE_KEY = f"{DOMAIN}.proxies"
_STORE_VERSION = 1
_STORE_SAVE_INTERVAL_S = 300

#: Devices named in a proxy's timeline. Past that the popup is a wall of rows;
#: the longest holders are the ones worth reading, and the answer says how many
#: were left out.
PROXY_TIMELINE_DEVICES = 12


class BlueSightCoordinator(DataUpdateCoordinator[BlueSightData]):
    """Feed per-proxy slot snapshots through the pure assembly function.

    Updates arrive two ways: a push from habluetooth's allocation callback
    (the fast path) and a slow poll backstop via ``update_interval``.
    """

    #: Strings for Home Assistant's configured language, resolved once at
    #: setup. Declared at class level so an instance built without
    #: ``__init__`` (the shell tests do this deliberately) still snapshots,
    #: with incident details left unrendered rather than crashing.
    catalogue: Catalogue | None = None
    #: The `bluesight_incident` publisher setup hung off this coordinator.
    #: Set by `async_setup_entry` and read only by diagnostics, which has to
    #: be able to say which incidents are announced open and has nothing else
    #: to reach it through. None until setup.
    incident_events: Any = None

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        config_entry: ConfigEntry,
        storm_window_s: float,
        storm_threshold: int,
        poll_interval_s: int,
        stalled_threshold_s: float = DEFAULT_STALLED_THRESHOLD_S,
        reboot_window_s: float = DEFAULT_REBOOT_WINDOW_S,
        reboot_threshold: int = DEFAULT_REBOOT_THRESHOLD,
        offline_grace_s: float = DEFAULT_OFFLINE_GRACE_S,
        idle_threshold_s: float = DEFAULT_IDLE_SLOT_THRESHOLD_S,
        bond_threshold: int = DEFAULT_BOND_THRESHOLD,
        catalogue: Catalogue | None = None,
        ledger: ActionLedger | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=poll_interval_s),
        )
        self.catalogue = catalogue
        self._window = FailureWindow(
            storm_window_s, storm_threshold, clock=time.monotonic
        )
        self._manager = adapter.get_manager()
        self._adapter = SlotAdapter(self._manager, on_change=self._handle_push)
        # Proxy-health wiring (Task 7). Reboots are counted in their own rolling
        # window (a proxy REMOVED event == one reboot signal), reusing the same
        # monotonic clock as the slot window.
        self._stalled_threshold_s = stalled_threshold_s
        self._reboot_window = FailureWindow(
            reboot_window_s, reboot_threshold, clock=time.monotonic
        )
        # Monotonic timestamp of the last snapshot in which each source was
        # seen online, so offline detection only fires for proxies we have
        # actually observed AND only once they have been missing longer than
        # the grace period (an OTA update drops a proxy for ~20-30s).
        self._last_online: dict[str, float] = {}
        self._offline_grace_s = offline_grace_s
        # The same fact on the other clock: when each proxy was last seen
        # online, in wall time, persisted. `_last_online` is monotonic and
        # restarts with the process, which is right for the offline incident
        # (a proxy is given a fresh grace period to reconnect at startup) and
        # wrong for the retirement Repair, whose whole question is whether a
        # proxy has been gone for a long time.
        self._last_seen_wall: dict[str, float] = {}
        self._last_save_at = -inf
        self._store: Store[dict[str, dict[str, float]]] = Store(
            hass, _STORE_VERSION, _STORE_KEY
        )
        # Last friendly name observed per source, so a proxy that drops out of
        # the health snapshot keeps its name instead of reverting to its MAC.
        self._names: dict[str, str] = {}
        # Whether each source was a connectable scanner when last seen, so a
        # proxy reported offline is not also reported as a passive scanner.
        self._connectable: dict[str, bool] = {}
        self._scanner_adapter = ScannerAdapter(
            self._manager,
            on_change=self._handle_push,
            on_removed=self._record_reboot,
        )
        # Turns slot releases into connection-failure events for the storm
        # window; see :mod:`.storm_signal` for why a release, not an
        # availability flap, is the observable signal.
        self._release_tracker = ReleaseTracker()
        # What BlueSight itself did, so a restart or a pause it asked for is
        # not read back as a reboot storm, an offline proxy or a pairing storm.
        # See `action_ledger`. Handed in by setup, which keeps it outside the
        # entry so it outlives a reload; see `_shared_ledger`.
        self.ledger = ledger if ledger is not None else ActionLedger(time.monotonic)
        # ESPHome proxy telemetry (v1.5). The deltas object is what makes the
        # firmware's monotonic SMP counters usable: it holds one baseline per
        # proxy across snapshots, so a counter that restarts reads as a reboot
        # rather than as a burst of failures. It therefore has to live as long
        # as the coordinator, and is pruned only by ``forget_proxy``.
        self._counter_deltas = CounterDeltas()
        # Time each proxy spends with no free slot, one window per source.
        # A pressure reading, not a fault: nothing detects on it. It exists so
        # a threshold can later be chosen from measurements across fleets
        # rather than argued from this one. Lives as long as the coordinator
        # and is pruned only by ``forget_proxy``.
        self._saturation: dict[str, SaturationWindow] = {}
        # The route each held slot took, read once as the slot appeared. Lives
        # as long as the coordinator: the reading is unrepeatable, because a
        # connected device stops advertising and every scanner forgets it
        # minutes later.
        self._path_tracker = PathTracker()
        # Proxy source -> registry device, as the last snapshot resolved it.
        self._snapshot_proxy_index: dict[str, str] | None = None
        # Every slot appearance per device over the last day: how often each
        # one reconnects, and through how many proxies. Published, not judged;
        # see :mod:`.history`. In memory only, like the saturation windows, and
        # `observed_s` says how much of the day a restart has left to go on.
        self._history = ConnectionHistory(
            CONNECTION_HISTORY_WINDOW_S, time.monotonic
        )
        # A week of time held per device and proxy, which is what says that a
        # device is away from the proxy it is usually on. Published, not
        # judged; see :mod:`.usual_proxy`.
        self._usual_proxy = UsualProxyTracker(time.monotonic)
        # How long a slot may sit without GATT traffic before the firmware's
        # reading is treated as a stuck slot. Bounded by the options schema;
        # ``detect_idle_slots`` deliberately carries no internal guard.
        self._idle_threshold_s = idle_threshold_s
        self._bond_threshold = bond_threshold
        # Set once if the availability lookup ever fails, so a broken signal
        # is observable instead of masquerading as "all devices present".
        self._availability_degraded = False
        # Set at shutdown so a push already queued on the loop cannot snapshot
        # a torn-down coordinator.
        self._stopped = False
        # The armed snapshot of the current push burst, if any.
        self._push_handle: asyncio.TimerHandle | None = None

    @property
    def storm_window(self) -> FailureWindow:
        """Rolling connection-failure window (read-only, for diagnostics)."""
        return self._window

    @property
    def reboot_window(self) -> FailureWindow:
        """Rolling proxy-reboot window (read-only, for diagnostics)."""
        return self._reboot_window

    @property
    def counter_baselines(self) -> dict[str, dict[str, int]]:
        """SMP counter baselines per proxy (read-only copy, for diagnostics).

        The copy is made by :attr:`.CounterDeltas.baselines`; nothing reached
        through this property can rearm a counter.
        """
        return self._counter_deltas.baselines

    def saturation_for(self, source: str) -> SaturationWindow | None:
        """The saturation window for ``source``, or None if never seen.

        Handed out rather than copied: the sensor only reads it, and copying a
        window every poll for every proxy would cost more than the reading is
        worth. Nothing here can open an incident, so a caller holding it cannot
        fabricate one -- the difference from ``counter_baselines``, which is
        copied precisely because a writer could.
        """
        return self._saturation.get(normalize_address(source))

    def saturation_readings(self) -> dict[str, tuple[float, float]]:
        """``(ratio, observed_s)`` per proxy online in the last snapshot.

        Online only: a proxy that dropped off the bus stops being recorded, so
        its window would go on reading whatever state it was last seen in.
        """
        online = {h.source for h in self.data.proxies_health if h.online}
        return {
            source: (window.ratio(), window.observed_s())
            for source, window in self._saturation.items()
            if source in online
        }

    @property
    def connection_history(self) -> ConnectionHistory:
        """Per-device connections over the last day (read-only use)."""
        return self._history

    @property
    def usual_proxy(self) -> UsualProxyTracker:
        """Which proxy each device is usually on (read-only use)."""
        return self._usual_proxy

    def device_timeline(self, address: str) -> dict[str, object]:
        """One device's stays over the window, in the shape the card draws.

        Asked for on demand through the WebSocket rather than published on a
        sensor: it changes with every connection, and the card only needs it
        for the one device a person tapped.
        """
        history = self._history
        timeline = history.timeline(address)
        names = self.data.proxy_display_names if self.data else {}
        stays = timeline.stays if timeline else ()
        sources = sorted({source for _, _, source in stays})
        index = {source: i for i, source in enumerate(sources)}
        return {
            "address": normalize_address(address),
            "window_s": history.window_s,
            "observed_s": round(history.stays_observed_s(), 1),
            "proxies": [names.get(source, source) for source in sources],
            "stays": [
                [round(start), round(end), index[source]]
                for start, end, source in stays
            ],
            "truncated": bool(timeline and timeline.truncated),
        }

    def proxy_timeline(self, source: str) -> dict[str, object]:
        """The devices that held a slot on one proxy, longest holders first.

        The other way round from :meth:`device_timeline`, and asked for on demand
        for the same reason. Capped at :data:`PROXY_TIMELINE_DEVICES` so that a
        proxy a hundred sensors passed through does not answer with a hundred
        rows nobody can read; ``omitted`` says how many were left out.
        """
        history = self._history
        source = normalize_address(source)
        data = self.data
        names = data.proxy_display_names if data else {}
        device_names = data.device_names if data else {}
        timelines = history.proxy_timeline(source)

        def held_s(timeline) -> float:
            return sum(start - end for start, end, _ in timeline.stays)

        ranked = sorted(timelines.items(), key=lambda item: (-held_s(item[1]), item[0]))
        shown = ranked[:PROXY_TIMELINE_DEVICES]
        return {
            "source": source,
            "name": names.get(source, source),
            "window_s": history.window_s,
            "observed_s": round(history.stays_observed_s(), 1),
            "devices": [
                {
                    "address": address,
                    "name": device_names.get(address, ""),
                    "stays": [[round(start), round(end)] for start, end, _ in tl.stays],
                    "truncated": tl.truncated,
                }
                for address, tl in shown
            ],
            "omitted": len(ranked) - len(shown),
        }

    def pairing_keys(self) -> dict[str, list[dict[str, object]]]:
        """Which proxy holds a pairing key for which device; asked for on demand."""
        return pairing_keys(self.data)

    @property
    def tracked_sources(self) -> set[str]:
        """Proxy sources seen online at least once since setup."""
        return set(self._last_online)

    def paused_owners(self) -> list[dict[str, Any]]:
        """The integrations BlueSight has paused; see
        :func:`.proxy_actions.describe_paused`."""
        return proxy_actions.describe_paused(self.hass, self.ledger)

    def proxy_device_id_for(
        self, source: str, *, from_snapshot: bool = False
    ) -> str | None:
        """The registry device of a proxy, by scanner record first.

        ``from_snapshot`` answers from the index the last snapshot built, for
        the questions asked while its incidents are published: once per open
        incident, more than once, each of which used to index the whole device
        registry again. A person's click leaves it off and reads the registry
        as it is now.
        """
        source = normalize_address(source)
        cached = getattr(self, "_snapshot_proxy_index", None)
        if from_snapshot and cached is not None:
            return cached.get(source)
        index = self._build_device_index()
        return build_proxy_index(
            self._scanner_device_records(), index.proxies
        ).get(source)

    async def async_setup(self) -> None:
        """Take the first snapshot, then start the push subscription.

        Refresh-before-start is deliberate: if the first refresh raises
        (ConfigEntryNotReady), the habluetooth callback was never registered,
        so there is no subscription to leak and no push can interleave with
        setup. HA retries setup from a clean slate.

        The stored last-seen map is read first, so the very first snapshot
        already knows which proxies have been gone for a long time.
        """
        await self._async_load_last_seen()
        await self.async_config_entry_first_refresh()
        self._adapter.start()
        self._scanner_adapter.start()

    async def _async_load_last_seen(self) -> None:
        """Read the persisted last-seen map, tolerating anything on disk.

        A corrupt or hand-edited file costs the retirement Repair its memory
        and nothing else, so it is read defensively rather than allowed to
        fail setup.
        """
        stored: dict[str, Any] = {}
        try:
            stored = await self._store.async_load() or {}
            last_seen = stored.get("last_seen", {})
            self._last_seen_wall = {
                normalize_address(source): float(seen)
                for source, seen in last_seen.items()
            }
        except (ValueError, TypeError, AttributeError, HomeAssistantError):
            _LOGGER.debug(
                "Could not read %s; starting fresh", _STORE_KEY, exc_info=True
            )
            self._last_seen_wall = {}
        # The windows are read on their own: a file whose last-seen map is
        # fine and whose history is not must keep the one and lose the other.
        try:
            self._restore_windows(stored)
        except (ValueError, TypeError, AttributeError, KeyError):
            _LOGGER.debug(
                "Could not restore the windows from %s; starting fresh",
                _STORE_KEY,
                exc_info=True,
            )
            # Whatever a failed restore half-applied goes with it.
            self._history = ConnectionHistory(
                CONNECTION_HISTORY_WINDOW_S, time.monotonic
            )
            self._saturation = {}
            self._usual_proxy = UsualProxyTracker(time.monotonic)

    def _restore_windows(self, stored: dict[str, Any]) -> None:
        """Take the saved history and saturation windows back, if there are any.

        A file written before 0.10.1 has neither, and no ``saved_at`` to date
        them by, which reads as nothing to restore.

        The downtime is the wall-clock gap since the file was written: the
        windows themselves run on a monotonic clock that restarted with the
        process, so wall time is the only thing that can say how long ago it
        was. A clock that went backwards counts as no downtime at all.
        """
        saved_at = stored.get("saved_at")
        if saved_at is None:
            return
        downtime_s = max(0.0, time.time() - float(saved_at))
        history = stored.get("history")
        if history:
            self._history.restore(history, downtime_s)
        for source, data in (stored.get("saturation") or {}).items():
            window = SaturationWindow(SATURATION_WINDOW_S, time.monotonic)
            window.restore(data, downtime_s)
            # A window with nothing restored is left out: it would only be
            # replaced by a fresh one at the first snapshot.
            if window.observed_s() > 0:
                self._saturation[normalize_address(source)] = window
        # Absent from a file written before 0.15.0: the week starts then.
        usual = stored.get("usual_proxy")
        if usual:
            self._usual_proxy.restore(usual, downtime_s)

    def offline_seconds(self) -> dict[str, float]:
        """How long each known proxy has been missing, in wall clock.

        Across restarts, unlike the ``offline_for`` the offline *incident* is
        judged on. See :func:`.incident_policy.retirement_candidates`.
        """
        now = time.time()
        return {
            source: max(0.0, now - seen)
            for source, seen in self._last_seen_wall.items()
        }

    def _store_payload(self) -> dict[str, Any]:
        """What goes into the store, gathered when the write actually happens.

        ``saved_at`` is wall time, because it is what says how long Home
        Assistant was down when the file is read back; the windows are written
        as ages for the reason :meth:`.ConnectionHistory.export` gives.
        """
        return {
            "saved_at": time.time(),
            "last_seen": dict(self._last_seen_wall),
            "history": self._history.export(),
            "saturation": {
                source: window.export() for source, window in self._saturation.items()
            },
            "usual_proxy": self._usual_proxy.export(),
        }

    def _save_last_seen(self, *, force: bool = False) -> None:
        """Write the store out, at most once per interval.

        Named for what it first held. It now carries the connection history and
        the saturation windows too, which is why a write is a little larger and
        no less rare: five minutes of them can be lost to a hard power cut.

        ``force`` is for a change a restart must not undo -- retiring a proxy
        -- which cannot wait behind the interval.
        """
        now = time.monotonic()
        if not force and now - self._last_save_at < _STORE_SAVE_INTERVAL_S:
            return
        self._last_save_at = now
        self._store.async_delay_save(self._store_payload)

    @callback
    def async_save_before_stop(self) -> None:
        """Ask for a write now: Home Assistant is stopping.

        Nothing unloads a config entry at shutdown, so without this a clean
        restart lost whatever was learnt since the last spaced write, exactly
        like the power cut the interval was sized for. The Store itself writes
        the pending data out in its final-write step.
        """
        self._save_last_seen(force=True)

    def _record_reboot(self, source: str) -> None:
        """Record a proxy REMOVED event as a reboot signal. Scheduled on the
        loop because the habluetooth scanner callback may run in an executor
        thread; mutating the reboot window off-loop would race the snapshot.

        Ordering: ``ScannerAdapter._handle`` schedules this record BEFORE it
        schedules the snapshot (via ``on_change``/``_handle_push``), both from
        the same thread through ``call_soon_threadsafe``, so the loop runs
        record-before-snapshot (FIFO) and the reboot is visible to the very
        snapshot triggered by the same event.

        Skipped while Home Assistant is stopping: shutdown unregisters every
        scanner, which would otherwise book a full set of phantom reboots.
        """
        if self._stopped or self.hass.is_stopping:
            return
        self.hass.loop.call_soon_threadsafe(
            self._book_reboot, normalize_address(source)
        )

    @callback
    def _book_reboot(self, source: str) -> None:
        """On the loop: book a reboot unless BlueSight asked for it.

        Decided here and not in `_record_reboot`, which may run off the loop
        while the ledger is only ever read and written on it.
        """
        if self.ledger.reboot_expected(source):
            return
        self._reboot_window.record(source)

    @callback
    def _handle_push(self) -> None:
        """Allocation-change push handler.

        habluetooth may invoke the registered callback from the event loop or
        an executor thread, so hop back onto the loop before touching
        coordinator state via ``async_set_updated_data``.
        """
        if self._stopped:
            return
        self.hass.loop.call_soon_threadsafe(self._schedule_push_snapshot)

    @callback
    def _schedule_push_snapshot(self) -> None:
        """Arm one snapshot for the burst this push belongs to.

        On the loop, so the handle needs no lock. A push arriving while a
        snapshot is already armed is absorbed by it: the snapshot reads the
        manager when it runs, so it sees that push's change too.
        """
        if self._stopped or self._push_handle is not None:
            return
        self._push_handle = self.hass.loop.call_later(
            _PUSH_SETTLE_S, self._push_snapshot
        )

    @callback
    def _push_snapshot(self) -> None:
        """Publish a snapshot from the loop, unless we shut down meanwhile.

        The stopped check is repeated here because ``async_shutdown`` may run
        between the ``call_soon_threadsafe`` scheduling and this callback.
        """
        self._push_handle = None
        if self._stopped:
            return
        self.async_set_updated_data(self._snapshot())

    async def _async_update_data(self) -> BlueSightData:
        """Poll backstop; the push path is the primary trigger."""
        return self._snapshot()

    def _snapshot(self) -> BlueSightData:
        now = time.monotonic()
        # Health first: it carries the friendly scanner names that _name_for
        # hands to the slot snapshot below. Normalize sources so they match the
        # reboot-window keys and _last_online (habluetooth yields upper-case,
        # but be defensive).
        health = [
            replace(h, source=normalize_address(h.source))
            for h in current_proxy_health(self._manager)
        ]
        for h in health:
            if h.name:
                self._names[h.source] = h.name
            if h.online:
                self._last_online[h.source] = now
                self._last_seen_wall[h.source] = time.time()
                self._connectable[h.source] = h.connectable
        if health:
            self._save_last_seen()
        offline_for = {src: now - seen for src, seen in self._last_online.items()}
        # A proxy seen before and gone now is *reported* offline, not omitted.
        # `health` itself stays the registered scanners: it is also the list of
        # proxies worth asking for telemetry, and these cannot answer.
        registered = {h.source for h in health}
        # What the proxy's `last_device_seen` sensor publishes while it is
        # gone: the time since it was last seen online, which is when it last
        # heard anything it could tell us about. On the wall clock, persisted,
        # where one exists: `offline_for` is restarted at every Home Assistant
        # start (see `restart_offline_clock`), which is right for the grace
        # period and made a proxy dead since yesterday read "12 s" after a
        # restart. No detector reads this field for an offline proxy --
        # `detect_stalled_proxies` judges online ones only, and the offline
        # incident has `offline_for` -- so only the sensor changes.
        offline_wall = self.offline_seconds()
        dropped_off = [
            ProxyHealth(
                source=src,
                name=self._names.get(src, src),
                connectable=self._connectable.get(src, False),
                online=False,
                seconds_since_detection=max(
                    offline_for[src], offline_wall.get(src, 0.0)
                ),
                device_count=0,
            )
            for src in sorted(self._last_online.keys() - registered)
        ]

        # Resolve availability from the device's HA entities rather than its
        # advertising presence: a connected device (holding a slot) stops
        # advertising, so advertisement-presence falsely flagged working,
        # persistently-connected devices as ghost slots. Build the MAC->device
        # index and grab the entity registry once per snapshot and reuse them
        # for every allocated address (avoid O(devices) per address).
        #
        # Built BEFORE the slot snapshot, not after: the same index also names
        # the devices holding the slots, and `current_proxy_slots` resolves
        # those names as it builds each `ProxySlots`.
        ent_reg = er.async_get(self.hass)
        index = self._build_device_index()
        mac_index = index.peripherals

        def device_for(address: str) -> DeviceRef | None:
            """Who holds this slot, for the card to show under the pips.

            Deliberately the *peripheral* index: a name is a claim about which
            device is on the other end of a BLE connection, and a Wi-Fi MAC is
            not evidence for that. An address it cannot account for gets no
            reference at all, and the card marks it -- which is the diagnostic,
            not a display defect: an address Home Assistant knows nothing about
            is holding one of a handful of connection slots.

            `address` arrives canonicalised from the adapter, matching how the
            index is keyed; normalized again here so this stays correct for any
            caller and costs a string operation.
            """
            device_id = mac_index.get(normalize_address(address))
            if device_id is None:
                return None
            return DeviceRef(name=index.names.get(device_id, ""), device_id=device_id)

        # `_name_for` and NOT the resolved display name: `ProxySlots.name` is
        # what the proxy's Home Assistant device is created with, and feeding
        # a registry-derived name back into device creation would write the
        # user's rename into the device's `name` field -- after which clearing
        # the rename would restore the rename. See `_display_names_for`.
        proxies = current_proxy_slots(self._manager, self._name_for, device_for)
        for proxy in proxies:
            # habluetooth registers a passive scanner with slots=0, free=0:
            # "no free slot" is true of it and means nothing, so it gets no
            # window at all and its sensor reads unknown rather than 100 %.
            if not proxy.is_connectable:
                continue
            window = self._saturation.get(proxy.source)
            if window is None:
                window = self._saturation[proxy.source] = SaturationWindow(
                    SATURATION_WINDOW_S, time.monotonic
                )
            window.record(proxy.is_full)
        # What to *say* about each proxy, resolved once for every detector
        # that names one.
        display_names = self._display_names_for(index)
        # Which proxy each connection went through, and which one heard the
        # device best -- read as the slot appears, because a connected device
        # stops advertising and the reading is gone minutes later. After
        # `display_names`, which is what names the stronger proxy.
        proxies = self._with_paths(proxies, display_names)
        proxies = self._with_history(proxies)
        # Memoized per snapshot: the release tracker asks about addresses that
        # are no longer allocated, so the answer set is wider than `proxies`.
        verdicts: dict[str, bool] = {}

        def alive(address: str) -> bool:
            norm = normalize_address(address)
            if norm not in verdicts:
                verdicts[norm] = self._device_is_alive(norm, mac_index, ent_reg)
            return verdicts[norm]

        # Normalize each allocated address exactly once and key availability by
        # that normalized form, matching what build_triage_data's detectors
        # normalize to internally.
        allocated = [a for p in proxies for a in p.allocated]
        availability = {normalize_address(a): alive(a) for a in allocated}
        # Devices BlueSight has just reloaded or paused read unavailable by its
        # own doing; judged as alive so no ghost is raised against them.
        quiet = self.ledger.quiet_addresses()
        for address in quiet & availability.keys():
            availability[address] = True

        # Proxy telemetry, read off each proxy's own Home Assistant device.
        # Sources come from the health snapshot first (every registered
        # scanner, the superset) and then from the allocation snapshot, so a
        # proxy that somehow reports allocations without a scanner entry is
        # still read; ``read_fleet_telemetry`` canonicalises and de-duplicates.
        # Both registry handles are hoisted: ``ent_reg`` and ``index`` are
        # built once per snapshot above and merely closed over here, so the
        # per-proxy work is one dict lookup plus one entity-registry query.
        proxy_index = build_proxy_index(self._scanner_device_records(), index.proxies)
        # Kept for `proxy_device_id_for(..., from_snapshot=True)`.
        self._snapshot_proxy_index = proxy_index
        telemetry = read_fleet_telemetry(
            [h.source for h in health] + [p.source for p in proxies],
            proxy_index.get,
            lambda device_id: er.async_entries_for_device(
                ent_reg, device_id, include_disabled_entities=False
            ),
            lambda entity_id: (
                s.state if (s := self.hass.states.get(entity_id)) else None
            ),
        )

        # After the telemetry, which says which proxy has a pairing key for whom.
        proxies = self._with_usual(proxies, health, telemetry, display_names)

        # Inferred failures, from every proxy that cannot measure its own.
        # After the telemetry read and not before it, because the evidence is
        # replaced *per proxy*: a proxy reporting SMP counters feeds the storm
        # window from those (in `build_triage_data`), and inferring the same
        # failure from the slot it released would count it twice into one
        # window with one threshold. `smp_failures` specifically -- a proxy
        # publishing only bonds or slots measures no failures, so the
        # heuristic is still all there is for it.
        measuring = {t.source for t in telemetry if t.smp_failures is not None}
        measured = [
            a for p in proxies if p.source in measuring for a in p.allocated
        ]
        for address in self._release_tracker.update(allocated, alive, measured):
            if address in quiet:
                continue
            self._window.record(address)

        return build_triage_data(
            proxies,
            availability,
            self._window,
            proxies_health=health + dropped_off,
            # A proxy BlueSight is restarting is missing by its own request.
            known_sources={
                s for s in self._last_online if not self.ledger.reboot_expected(s)
            },
            reboot_window=self._reboot_window,
            stalled_threshold_s=self._stalled_threshold_s,
            offline_for=offline_for,
            offline_grace_s=self._offline_grace_s,
            availability_degraded=self._availability_degraded,
            catalogue=self.catalogue,
            telemetry=telemetry,
            counter_deltas=self._counter_deltas,
            idle_threshold_s=self._idle_threshold_s,
            bond_threshold=self._bond_threshold,
            # A fresh dict per snapshot: `_names` keeps growing across
            # snapshots and the detectors must not be handed a mapping that
            # mutates under them. `resolve_proxy_names` builds one.
            proxy_names=display_names,
            # Every address Home Assistant can resolve to a device -- NOT the
            # keys of `availability`, which cover every *allocated* address with
            # the unmanaged ones biased to "alive"; passing those would stand
            # `detect_idle_slots` down for exactly the devices it exists to
            # cover. Nor the allocated subset of the index: allocation is a
            # separate question that `detect_idle_slots` asks separately, per
            # proxy, from `proxies` above -- an address habluetooth does not
            # list as allocated is not thereby *unmanaged*, and narrowing this
            # set by allocation would call a registry device unmanaged the
            # moment its slot went missing from a snapshot (a stale text sensor
            # between publishes is the ordinary cause) and hand it to the
            # detector that judges devices Home Assistant cannot judge. See
            # `DeviceIndex.managed_addresses`.
            managed_addresses=index.managed_addresses,
            # Deliberately the *peripheral* index, for the same reason
            # `device_for` uses it: a name is a claim about which device is on
            # the other end of a BLE link, and a Wi-Fi MAC is not evidence for
            # that. Addresses it cannot account for are simply absent, and the
            # incident sensor publishes "" for them.
            device_names={
                address: index.names.get(device_id, "")
                for address, device_id in index.peripherals.items()
            },
        )

    def remember_proxies(self, records: Iterable[tuple[str, str]]) -> None:
        """Start tracking proxies known from a previous run.

        ``records`` are ``(source, name)`` pairs read back from the device
        registry (:func:`.device_index.own_proxy_records`). Without this, "seen
        online once, remembered for good" held only until the next restart --
        and an options edit reloads the entry, so a dead proxy's incident was
        one click from disappearing.

        A remembered proxy is stamped *now*, so it gets the full grace period
        to show up, and one already seen in this run is left alone: what was
        observed beats what was stored.
        """
        now = time.monotonic()
        wall = time.time()
        for source, name in records:
            norm = normalize_address(source)
            self._last_online.setdefault(norm, now)
            # Only where the store knows nothing: an upgrade, or a proxy whose
            # device predates this map. Its retirement clock then starts here,
            # which is late rather than wrong.
            self._last_seen_wall.setdefault(norm, wall)
            if name:
                self._names.setdefault(norm, name)

    def restart_offline_clock(self) -> None:
        """Give every tracked proxy a fresh grace period, from now.

        Called once Home Assistant has finished starting. This integration can
        be set up minutes before an ESPHome proxy reconnects, and counting that
        wait against the proxy would raise an offline alert on every restart.
        A proxy that is online is restamped by every snapshot anyway, so this
        only ever moves the ones still missing.
        """
        now = time.monotonic()
        for source in self._last_online:
            self._last_online[source] = now

    def retire_proxy(self, source: str) -> bool:
        """Forget ``source`` if it is gone; say whether its device may go too.

        False for a proxy that is still a registered scanner: deleting its
        device would orphan entities that are reporting, and the next reload
        would recreate it anyway. True otherwise -- including for a source
        never tracked in this run, which is what a device left over from a
        long-retired proxy looks like.
        """
        norm = normalize_address(source)
        if any(h.online and h.source == norm for h in self.data.proxies_health):
            return False
        self.forget_proxy(norm)
        return True

    def _with_paths(
        self, proxies: list[ProxySlots], proxy_names: dict[str, str]
    ) -> list[ProxySlots]:
        """The same proxies, each carrying the route of the slots it holds.

        Attached here rather than filled in by ``current_proxy_slots``: the
        route is read from habluetooth's *advertisement* view, which is a
        different question from the allocation snapshot, and it needs the
        resolved proxy names that only exist at this point.
        """
        paths = self._path_tracker.update(
            proxies, lambda address: current_signal_by_proxy(self._manager, address)
        )
        if not paths:
            return proxies
        by_source: dict[str, dict[str, dict[str, object]]] = {}
        for (source, address), path in paths.items():
            by_source.setdefault(source, {})[address] = path_attributes(
                path, proxy_names
            )
        return [replace(p, paths=by_source.get(p.source, {})) for p in proxies]

    def _with_history(self, proxies: list[ProxySlots]) -> list[ProxySlots]:
        """Count this snapshot's new slots, and hand each held one its day."""
        self._history.update(
            (p.source, address) for p in proxies for address in p.allocated
        )
        out = []
        for proxy in proxies:
            histories = {}
            for address in proxy.allocated:
                published = history_attributes(self._history.for_address(address))
                if published is not None:
                    histories[normalize_address(address)] = published
            out.append(replace(proxy, histories=histories) if histories else proxy)
        return out

    def _with_usual(
        self,
        proxies: list[ProxySlots],
        health: list[ProxyHealth],
        telemetry: list[ProxyTelemetry],
        proxy_names: dict[str, str],
    ) -> list[ProxySlots]:
        """Advance the week, and mark the devices away from their usual proxy.

        Only while that proxy is online: with it gone, being elsewhere is the
        fleet working as it should.

        ``key_missing`` is said only on evidence, a proxy that publishes its
        key list and does not have this device in it while the one holding it
        does. A proxy without the ESPHome component says nothing either way.

        No duration and no share: both move at every snapshot, and this goes
        through the recorder.
        """
        self._usual_proxy.update(
            (p.source, address) for p in proxies for address in p.allocated
        )
        online = {normalize_address(h.source) for h in health if h.online}
        keys = {
            normalize_address(t.source): {normalize_address(a) for a in t.bonds}
            for t in telemetry
            if t.bonds is not None
        }
        out = []
        for proxy in proxies:
            holder_keys = keys.get(normalize_address(proxy.source), set())
            usuals: dict[str, dict[str, object]] = {}
            for address in map(normalize_address, proxy.allocated):
                usual = self._usual_proxy.away_from(address)
                if usual is None or usual not in online:
                    continue
                usuals[address] = {
                    "source": usual,
                    "name": proxy_names.get(usual, usual),
                    "key_missing": address in holder_keys
                    and usual in keys
                    and address not in keys[usual],
                }
            out.append(replace(proxy, usuals=usuals) if usuals else proxy)
        return out

    def forget_proxy(self, source: str) -> bool:
        """Stop tracking a source, clearing any open ``proxy_offline`` incident.

        A retired or replaced proxy stays in ``_last_online`` forever and would
        otherwise alert as offline for good. Returns True if the source was
        actually being tracked. The caller is responsible for refreshing.
        """
        norm = normalize_address(source)
        self._names.pop(norm, None)
        self._connectable.pop(norm, None)
        if self._last_seen_wall.pop(norm, None) is not None:
            self._save_last_seen(force=True)
        # A retired proxy must not keep a counter baseline. A replacement that
        # reuses the MAC would otherwise inherit a stranger's counter and
        # replay the whole difference as a burst of measured failures.
        self._counter_deltas.forget(norm)
        # A retired proxy's pressure history describes a proxy that is gone.
        self._saturation.pop(norm, None)
        self._usual_proxy.forget(norm)
        return self._last_online.pop(norm, None) is not None

    def _name_for(self, source: str) -> str:
        """Friendly name for a proxy MAC, from the last health snapshot.

        Falls back to the raw MAC for a source we have never seen as a
        registered scanner. Names are remembered across snapshots so a proxy
        that drops off the bus keeps the name its entities were created with —
        every entity on a proxy device must report the SAME device name, or the
        device registry ends up storing whichever entity was written last.
        """
        return self._names.get(normalize_address(source), source)

    def _display_names_for(self, index: DeviceIndex) -> dict[str, str]:
        """What to *call* each proxy in incident text, per snapshot.

        habluetooth's scanner name for a current ESPHome proxy is a node name
        with its MAC glued on -- "atomebuanderie (D0:CF:13:0F:05:5A)". It is a
        reasonable device name, seen once; it is unreadable inside a
        ``bond_lost`` detail, which names the proxy twice on purpose (where it
        failed, and where to re-pair, because Home Assistant picks the route
        and "re-pair the device" would not be advice). When the user has
        renamed the proxy's BlueSight device, that name is what the card, the
        proxy's sensors and everything else in Home Assistant already show, so
        it is what the sentence must say.

        Resolved at *render* time and never fed back into device creation.
        ``_name_for`` -- the resolver `current_proxy_slots` fills
        ``ProxySlots.name`` from, which `sensor` and `binary_sensor` pass to
        ``DeviceInfo`` -- deliberately still answers the habluetooth name. Two
        reasons, and either alone would settle it:

        * Home Assistant never writes ``name_by_user``; an integration writes
          ``name``. Naming the device from its own ``name_by_user`` would copy
          the rename into ``name``, and a user who then cleared the rename
          would get the rename back. The way out of the loop is not to enter
          it: the field an integration owns keeps the value that integration
          knows.
        * Every entity on a proxy device must report the SAME device name (see
          ``_name_for``). Entities are constructed at different times, and a
          rename landing between two constructions would give the registry two
          different answers to store. The habluetooth name is one answer for
          all of them.

        Names for proxies no scanner currently reports are carried through
        rather than dropped: a retired proxy's incident stays readable, and
        the detectors only look up sources they hold.
        """
        return resolve_proxy_names(self._names, index.proxy_user_names)

    def _build_device_index(self) -> DeviceIndex:
        """Index the device registry by MAC; see :mod:`.device_index`.

        Only the Home Assistant half of the job lives here: fetching the
        devices and naming the two connection types. The rule itself is pure
        and unit-tested without Home Assistant, which matters because it is
        where two subsystems' idea of "the address of a thing" must agree --
        habluetooth's peripheral addresses AND its scanner sources, the latter
        being the ESPHome device's *network* MAC.

        Built once per snapshot and reused for every allocated address and
        every proxy. On a registry-lookup failure we fail toward empty indexes
        -- every device reads as alive, and no proxy resolves, so telemetry is
        simply absent for that snapshot -- and flag the signal as degraded,
        matching the rest of the availability path.
        """
        try:
            return build_device_index(
                registry_devices(dr.async_get(self.hass)),
                bluetooth_connection=dr.CONNECTION_BLUETOOTH,
                network_connection=dr.CONNECTION_NETWORK_MAC,
                # Also read back what the user renamed *our own* per-proxy
                # devices to, so incident text calls a proxy what the card
                # and its sensors call it. See `_display_names_for`.
                own_domain=DOMAIN,
            )
        except _AVAILABILITY_ERRORS:
            self._flag_degraded("<device index build>")
            return DeviceIndex(peripherals={}, proxies={})

    def _scanner_device_records(self) -> list[tuple[str | None, str | None]]:
        """``(source, device_id)`` for every Bluetooth scanner config entry.

        This is how a proxy is resolved to its Home Assistant device: an
        identity Home Assistant already records, rather than a MAC correlation
        that a current ESPHome proxy would lose (see
        :func:`.device_index.build_proxy_index`). Read once per snapshot.

        A failure here is **not** flagged as a degraded availability signal: it
        costs telemetry, not ghost detection, and the MAC fallback still
        answers for older proxies. Debug-logged and shrugged off.
        """
        try:
            return [
                (
                    entry.data.get(_CONF_SOURCE),
                    entry.data.get(_CONF_SOURCE_DEVICE_ID),
                )
                for entry in self.hass.config_entries.async_entries(_BLUETOOTH_DOMAIN)
            ]
        except _AVAILABILITY_ERRORS:
            _LOGGER.debug(
                "Could not read the Bluetooth scanner config entries; falling "
                "back to MAC correlation for proxy telemetry",
                exc_info=True,
            )
            return []

    def _device_is_alive(
        self, address: str, mac_index: dict[str, str], ent_reg: er.EntityRegistry
    ) -> bool:
        """Availability signal: is the device holding this slot still alive?

        Resolves the address to its HA device (via the prebuilt MAC index) and
        judges liveness from that device's entity states (see
        :func:`is_device_alive`). Biased toward "alive" on purpose: the point
        is to stop false ghost positives for working, persistently-connected
        devices; genuine slot leaks are still caught exactly by the deadlock
        detector. If the lookup breaks we fail toward alive, flag the signal as
        degraded, and warn (once) so the breakage is loud and observable.
        """
        try:
            device_id = mac_index.get(normalize_address(address))
            if device_id is None:
                return is_device_alive(None)
            states = [
                st.state
                for e in er.async_entries_for_device(
                    ent_reg, device_id, include_disabled_entities=False
                )
                if (st := self.hass.states.get(e.entity_id)) is not None
            ]
            return is_device_alive(states)
        except _AVAILABILITY_ERRORS:
            self._flag_degraded(address)
            return True

    def _flag_degraded(self, address: str) -> None:
        """Warn once and mark the availability signal as degraded."""
        if not self._availability_degraded:
            _LOGGER.warning(
                "BlueSight availability lookup failed; ghost-slot "
                "detection is degraded (assuming devices alive). "
                "First failure for %s",
                address,
                exc_info=True,
            )
        self._availability_degraded = True

    async def async_shutdown(self) -> None:
        """Stop the push subscriptions and tear down the coordinator.

        ``_stopped`` is set before unsubscribing so a push already queued on the
        loop no-ops instead of snapshotting a torn-down coordinator.
        """
        self._stopped = True
        if self._push_handle is not None:
            self._push_handle.cancel()
            self._push_handle = None
        self._scanner_adapter.stop()
        self._adapter.stop()
        # A reload (an options edit) builds the next coordinator from the file,
        # so write what this one knows rather than what it knew up to five
        # minutes ago. Never at the price of the unload itself.
        try:
            await self._store.async_save(self._store_payload())
        except Exception as err:  # a full disk must not block an unload
            _LOGGER.warning("BlueSight could not save its history: %s", err)
        await super().async_shutdown()
