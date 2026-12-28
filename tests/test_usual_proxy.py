"""The proxy a device usually connects through, learned from time held."""
import json

import pytest

from custom_components.bluesight.usual_proxy import (
    AWAY_S,
    BUCKET_S,
    MIN_HELD_S,
    UsualProxyTracker,
)

HOUR = 3600.0
DAY = 24 * HOUR
DEV = "AA:BB:CC:DD:EE:01"
OTHER = "AA:BB:CC:DD:EE:02"
P1 = "D0:CF:13:0F:05:5A"
P2 = "14:2B:2F:A0:34:4A"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def tracker(clock):
    return UsualProxyTracker(clock)


def hold(tracker, clock, held, seconds, step=300.0):
    """Keep ``held`` for ``seconds``, with a snapshot every ``step``."""
    tracker.update(held)
    end = clock.now + seconds
    while clock.now < end:
        clock.now = min(end, clock.now + step)
        tracker.update(held)


# --------------------------------------------------------------- learning


def test_nothing_is_usual_before_a_day_held(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], MIN_HELD_S - HOUR)
    assert tracker.usual(DEV) is None


def test_a_proxy_that_held_the_device_for_a_day_is_usual(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], MIN_HELD_S)
    assert tracker.usual(DEV) == P1


def test_an_unknown_device_has_no_usual_proxy(tracker):
    assert tracker.usual(DEV) is None


def test_a_device_split_between_two_proxies_has_no_usual_one(tracker, clock):
    for _ in range(4):
        hold(tracker, clock, [(P1, DEV)], 10 * HOUR)
        hold(tracker, clock, [(P2, DEV)], 6 * HOUR)
    assert tracker.usual(DEV) is None


def test_seventy_percent_is_enough(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 28 * HOUR)
    hold(tracker, clock, [(P2, DEV)], 12 * HOUR)
    assert tracker.usual(DEV) == P1


def test_half_a_day_elsewhere_does_not_change_what_is_usual(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 3 * DAY)
    hold(tracker, clock, [(P2, DEV)], 12 * HOUR)
    assert tracker.usual(DEV) == P1


def test_a_device_moved_for_good_gets_a_new_usual_proxy(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 7 * DAY)
    hold(tracker, clock, [(P2, DEV)], 8 * DAY)
    assert tracker.usual(DEV) == P2


def test_brief_connections_never_add_up_to_a_usual_proxy(tracker, clock):
    for _ in range(7 * 24):
        hold(tracker, clock, [(P1, DEV)], 10)
        hold(tracker, clock, [], HOUR - 10)
    assert tracker.usual(DEV) is None


def test_time_older_than_the_window_is_dropped(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [], 9 * DAY, step=HOUR)
    assert tracker.usual(DEV) is None
    assert tracker.export()["buckets"] == []


def test_devices_are_counted_apart(tracker, clock):
    hold(tracker, clock, [(P1, DEV), (P2, OTHER)], MIN_HELD_S)
    assert tracker.usual(DEV) == P1
    assert tracker.usual(OTHER) == P2


def test_addresses_are_normalised(tracker, clock):
    hold(tracker, clock, [(P1.lower(), DEV.lower())], MIN_HELD_S)
    assert tracker.usual(DEV.lower()) == P1


# --------------------------------------------------------------- away


def test_a_device_on_its_usual_proxy_is_not_away(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    assert tracker.away_from(DEV) is None


def test_away_is_said_after_ten_minutes(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], AWAY_S - 1, step=60)
    assert tracker.away_from(DEV) is None
    hold(tracker, clock, [(P2, DEV)], 1)
    assert tracker.away_from(DEV) == P1


def test_going_back_ends_it_at_once(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], HOUR)
    tracker.update([(P1, DEV)])
    assert tracker.away_from(DEV) is None


def test_a_reconnection_elsewhere_does_not_start_the_wait_again(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], AWAY_S - 60, step=60)
    hold(tracker, clock, [], 30, step=30)
    hold(tracker, clock, [(P2, DEV)], 60, step=30)
    assert tracker.away_from(DEV) == P1


def test_a_long_disconnection_does_start_the_wait_again(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], AWAY_S)
    hold(tracker, clock, [], DAY)
    tracker.update([(P2, DEV)])
    assert tracker.away_from(DEV) is None


def test_a_device_nobody_holds_is_not_away(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], AWAY_S)
    tracker.update([])
    assert tracker.away_from(DEV) is None


def test_held_by_both_is_not_away(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P1, DEV), (P2, DEV)], HOUR)
    assert tracker.away_from(DEV) is None


# --------------------------------------------------------------- forgetting


def test_a_retired_proxy_is_forgotten(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], HOUR)
    tracker.forget(P1.lower())
    assert tracker.usual(DEV) is None
    assert tracker.away_from(DEV) is None


# --------------------------------------------------------------- persistence


def _restored(tracker, downtime_s):
    data = json.loads(json.dumps(tracker.export()))
    clock = Clock()
    clock.now = 5.0
    fresh = UsualProxyTracker(clock)
    fresh.restore(data, downtime_s)
    return fresh, clock


def test_a_restart_keeps_what_was_learned(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    fresh, _ = _restored(tracker, 60)
    assert fresh.usual(DEV) == P1


def test_downtime_counts_for_nobody(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], MIN_HELD_S - HOUR)
    fresh, fresh_clock = _restored(tracker, 2 * HOUR)
    fresh.update([(P1, DEV)])
    assert fresh.usual(DEV) is None
    hold(fresh, fresh_clock, [(P1, DEV)], HOUR)
    assert fresh.usual(DEV) == P1


def test_a_long_downtime_ages_the_days_out(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    fresh, _ = _restored(tracker, 9 * DAY)
    assert fresh.usual(DEV) is None


def test_the_wait_starts_again_after_a_restart(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    hold(tracker, clock, [(P2, DEV)], HOUR)
    fresh, fresh_clock = _restored(tracker, 60)
    fresh.update([(P2, DEV)])
    assert fresh.away_from(DEV) is None
    hold(fresh, fresh_clock, [(P2, DEV)], AWAY_S)
    assert fresh.away_from(DEV) == P1


def test_a_tracker_already_watching_refuses_an_older_file(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 2 * DAY)
    data = tracker.export()
    busy = UsualProxyTracker(clock)
    hold(busy, clock, [(P2, DEV)], MIN_HELD_S)
    busy.restore(data, 0)
    assert busy.usual(DEV) == P2


def test_the_file_holds_a_bounded_number_of_days(tracker, clock):
    hold(tracker, clock, [(P1, DEV)], 30 * DAY, step=HOUR)
    assert len(tracker.export()["buckets"]) <= 7 * DAY / BUCKET_S + 1
