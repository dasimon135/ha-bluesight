"""What BlueSight itself did to the network, and for how long it matters.

No Home Assistant dependency; fully unit-testable with plain pytest.

Every action BlueSight can take produces the signal one of its own detectors
watches. A restart is a reboot and a stretch offline. A pause unloads an
integration, which releases its slots while its entities read unavailable:
word for word what :class:`.storm_signal.ReleaseTracker` counts as a failed
connection. A reload does the same, once. This ledger is how the coordinator
tells its own doing from a fault.

Memory only, on purpose. A Home Assistant restart ends every pause (a pause is
an unload, and setup loads every entry again) and every expected reboot is
long over by the time it is back, so an empty ledger is the right state after
one.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from .model import normalize_address

#: How long after BlueSight asks a proxy to restart its reboot is its own doing.
#: An ESP32 is back on the bus in well under a minute; five leaves room for a
#: slow Wi-Fi association without stretching into the next real fault.
EXPECTED_REBOOT_S = 300.0
#: The least time between two restarts of one proxy by BlueSight. What stops a
#: looping automation from keeping a proxy down.
RESTART_COOLDOWN_S = 600.0
#: How long a reloaded device is left out of the detectors. A reload releases
#: the slot and leaves the entities unavailable until the device reconnects,
#: and a thermostat that was holding a connection stops advertising, so it can
#: take minutes to be found again: a Daikin BRC1H measured 2 min 10 s, failing
#: attempts all the while. Five minutes, as for an expected reboot, and as long
#: as the storm window those failures would otherwise fill.
RELOAD_QUIET_S = 300.0


class ActionLedger:
    """Restarts, reloads and pauses BlueSight performed."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._restarts: dict[str, float] = {}
        self._reloads: dict[str, float] = {}
        self._paused: dict[str, list[str]] = {}

    def record_restart(self, source: str) -> None:
        self._restarts[normalize_address(source)] = self._clock()

    def restart_blocked_since(self, source: str) -> float | None:
        """When BlueSight last restarted ``source``, if still inside the cooldown."""
        at = self._restarts.get(normalize_address(source))
        if at is None or self._clock() - at > RESTART_COOLDOWN_S:
            return None
        return at

    def restart_cooldown_left(self, source: str) -> float | None:
        """Seconds until BlueSight may restart ``source`` again, or None.

        On the ledger because the ledger holds the clock the cooldown runs on;
        the refusal message tells the user how long to wait.
        """
        at = self.restart_blocked_since(source)
        if at is None:
            return None
        return RESTART_COOLDOWN_S - (self._clock() - at)

    def reboot_expected(self, source: str) -> bool:
        at = self._restarts.get(normalize_address(source))
        return at is not None and self._clock() - at <= EXPECTED_REBOOT_S

    def record_reload(self, address: str) -> None:
        self._reloads[normalize_address(address)] = self._clock()

    def pause(self, entry_id: str, addresses: Iterable[str]) -> None:
        self._paused[entry_id] = [normalize_address(a) for a in addresses]

    def resume(self, entry_id: str) -> list[str] | None:
        """Forget the pause; return the addresses it covered, or None."""
        return self._paused.pop(entry_id, None)

    def entry_paused(self, entry_id: str) -> bool:
        return entry_id in self._paused

    def paused_entries(self) -> dict[str, list[str]]:
        return {k: list(v) for k, v in self._paused.items()}

    def quiet_addresses(self) -> set[str]:
        """Device addresses the detectors must not judge right now."""
        now = self._clock()
        quiet = {a for a, at in self._reloads.items() if now - at <= RELOAD_QUIET_S}
        for addresses in self._paused.values():
            quiet.update(addresses)
        return quiet
