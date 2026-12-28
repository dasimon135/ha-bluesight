"""Which proxy a device usually connects through, learned from time held.

Pure logic with an injected clock, like :mod:`.history`; no Home Assistant.

Home Assistant picks a proxy at every connection. After a restart, or a proxy
that was away for a moment, a device can land on another one and stay there for
days: it works, so nothing is wrong, and nothing says that the proxy placed
beside it sits empty while a busier one spends a slot on it.

**Learned over days, not taken from the day's history.** On a 24 h window, a
device misplaced for half a day would already have made the wrong proxy the
usual one. A week of daily totals keeps the memory; a device moved for good
tips the balance by itself after a few days.

**Published, not judged**, for the reason :mod:`.history` gives. A device can
be perfectly well on another proxy, so this is a line on the card and never an
incident.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from .model import normalize_address

#: Width of one bucket of totals.
BUCKET_S = 24 * 3600.0
#: How far back the totals reach.
WINDOW_S = 7 * BUCKET_S
#: The least time a device must have been held, all proxies together, before
#: anything is called usual. A sensor that connects for ten seconds an hour
#: never gets there, which is intended: for it, a route is a coin toss.
MIN_HELD_S = 24 * 3600.0
#: The share of that time one proxy must account for. Measured on one fleet,
#: the devices that stay connected spend 80 to 100 % of a day on one proxy.
USUAL_SHARE = 0.70
#: How long a device must have been elsewhere before it is worth a line. Longer
#: than a proxy takes to come back from a restart and take its devices again.
AWAY_S = 600.0


@dataclass(slots=True)
class _Away:
    since: float
    last_held: float


class UsualProxyTracker:
    """Time held per device and proxy, in daily totals over a week."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        # [start, {address: {source: seconds}}], oldest first.
        self._buckets: deque[tuple[float, dict[str, dict[str, float]]]] = deque()
        # Held (source, address) pairs at the last snapshot, and when that was.
        # None until the first one: a slot already held then has been held for
        # an unknown time, and only what is watched counts.
        self._held: set[tuple[str, str]] | None = None
        self._at = 0.0
        self._away: dict[str, _Away] = {}

    def update(self, held: Iterable[tuple[str, str]]) -> None:
        """Advance one snapshot with the slots held now, as (source, address)."""
        now = self._clock()
        current = {
            (normalize_address(source), normalize_address(address))
            for source, address in held
        }
        if self._held:
            self._credit(self._held, now)
        self._held = current
        self._at = now
        self._evict(now)
        self._update_away(now)

    def _credit(self, pairs: set[tuple[str, str]], now: float) -> None:
        elapsed = now - self._at
        if elapsed <= 0:
            return
        if not self._buckets or now - self._buckets[-1][0] >= BUCKET_S:
            self._buckets.append((now, {}))
        totals = self._buckets[-1][1]
        for source, address in pairs:
            by_source = totals.setdefault(address, {})
            by_source[source] = by_source.get(source, 0.0) + elapsed

    def _evict(self, now: float) -> None:
        while self._buckets and self._buckets[0][0] + BUCKET_S <= now - WINDOW_S:
            self._buckets.popleft()

    def _update_away(self, now: float) -> None:
        holders = self._holders()
        for address, sources in holders.items():
            usual = self.usual(address)
            if usual is None or usual in sources:
                self._away.pop(address, None)
                continue
            away = self._away.get(address)
            # A device between two connections is still away; one that was gone
            # for as long as the wait itself starts it again.
            if away is None or now - away.last_held > AWAY_S:
                self._away[address] = _Away(since=now, last_held=now)
            else:
                away.last_held = now
        for address in list(self._away):
            if address not in holders and now - self._away[address].last_held > AWAY_S:
                del self._away[address]

    def _holders(self) -> dict[str, set[str]]:
        holders: dict[str, set[str]] = {}
        for source, address in self._held or ():
            holders.setdefault(address, set()).add(source)
        return holders

    def usual(self, address: str) -> str | None:
        """The proxy that holds this device most of the time, or None."""
        address = normalize_address(address)
        totals: dict[str, float] = {}
        for _, by_address in self._buckets:
            for source, seconds in by_address.get(address, {}).items():
                totals[source] = totals.get(source, 0.0) + seconds
        held_s = sum(totals.values())
        if not totals or held_s < MIN_HELD_S:
            return None
        source, seconds = max(totals.items(), key=lambda item: (item[1], item[0]))
        return source if seconds / held_s >= USUAL_SHARE else None

    def away_from(self, address: str) -> str | None:
        """The usual proxy of a device held elsewhere for long enough to say so.

        None for a device on its usual proxy, without one, held by nobody, or
        that only just moved.
        """
        address = normalize_address(address)
        away = self._away.get(address)
        if (
            away is None
            or address not in {held for _, held in self._held or ()}
            or self._clock() - away.since < AWAY_S
        ):
            return None
        return self.usual(address)

    def forget(self, source: str) -> None:
        """Drop a retired proxy, which is nobody's usual one any more."""
        source = normalize_address(source)
        for _, by_address in self._buckets:
            for address in list(by_address):
                by_address[address].pop(source, None)
                if not by_address[address]:
                    del by_address[address]
        # The wait was measured against a proxy that may no longer be the usual
        # one; the next snapshot starts it again where it still applies.
        self._away.clear()

    # ---------------------------------------------------------- persistence

    def export(self) -> dict[str, Any]:
        """The totals as plain JSON, dated by age as in :mod:`.history`."""
        now = self._clock()
        return {
            "buckets": [
                [
                    now - start,
                    {
                        address: {src: round(s, 1) for src, s in by_source.items()}
                        for address, by_source in by_address.items()
                    },
                ]
                for start, by_address in self._buckets
            ]
        }

    def restore(self, data: dict[str, Any], downtime_s: float) -> None:
        """Take saved totals back, ``downtime_s`` after they were written.

        Only before the first snapshot, for the reason
        :meth:`.ConnectionHistory.restore` gives. The downtime ages the totals
        and is credited to nobody: nothing was watching.
        """
        if self._held is not None or self._buckets:
            return
        now = self._clock()
        downtime_s = max(0.0, downtime_s)
        # Built whole before it is kept, so a corrupt file leaves nothing behind.
        restored = [
            (
                now - float(age) - downtime_s,
                {
                    normalize_address(address): {
                        normalize_address(src): float(s) for src, s in by_source.items()
                    }
                    for address, by_source in by_address.items()
                },
            )
            for age, by_address in data["buckets"]
        ]
        self._buckets = deque(restored)
        self._evict(now)
