"""2.12.0: the cloud's lifetime counters grow by Tesla's day totals.

Tesla's lifetime history nets energy that went both ways within each 4-hour
entry (a site checked in December 2026: battery and grid 3-5 % low for the
year), so after starting from it the counters add each finished day's own
total instead (CloudEnergy)."""
from __future__ import annotations

from datetime import date, timedelta

from custom_components.tesla_tedapi.cloud_energy import CATCH_UP_DAYS, CloudEnergy

D1 = date(2026, 12, 16)
D2 = D1 + timedelta(days=1)


def test_starts_from_the_lifetime_history_less_today() -> None:
    energy = CloudEnergy()
    assert energy.needs_lifetime(D1, {}) and energy.missed_days(D1) == []
    assert energy.update(D1, {"battery": 5.0}, {}, None) is None  # nothing to start from yet
    assert energy.day is None
    # The lifetime history counts today's energy too: it continues from that figure.
    assert energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0}) == {"battery": 1000.0}
    assert energy.base == {"battery": 995.0} and not energy.needs_lifetime(D1, {})
    # Later today: the day's total grows, the lifetime history isn't needed.
    assert energy.update(D1, {"battery": 7.5}, {}, None) == {"battery": 1002.5}
    # A counter never goes back, and a key new today starts from it.
    assert energy.update(D1, {"battery": 6.0, "generator": 1.0}, {}, None) == {"battery": 1002.5, "generator": 1.0}
    # An answer for an earlier day changes nothing.
    assert energy.update(D1 - timedelta(days=1), {"battery": 50.0}, {}, None) == {"battery": 1002.5, "generator": 1.0}


def test_a_finished_day_adds_its_own_total() -> None:
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    assert energy.missed_days(D2) == [D1] and not energy.needs_lifetime(D2, {D1: None})
    # Read again after midnight: 18.3 kWh for the whole day, 0.5 so far today.
    assert energy.update(D2, {"battery": 0.5}, {D1: {"battery": 18.3}}, None) == {"battery": 1013.8}
    assert energy.day == D2 and energy.base == {"battery": 1013.3}


def test_a_finished_day_that_cant_be_read_keeps_its_last_totals() -> None:
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    energy.update(D1, {"battery": 18.0}, {}, None)
    assert energy.update(D2, {"battery": 0.5}, {D1: None}, None) == {"battery": 1013.5}


def test_missed_days_are_read_one_by_one() -> None:
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    later = D1 + timedelta(days=3)
    days = energy.missed_days(later)
    assert days == [D1, D1 + timedelta(days=1), D1 + timedelta(days=2)]
    finished = dict(zip(days, ({"battery": 10.0}, {"battery": 20.0}, {"battery": 30.0}), strict=True))
    assert not energy.needs_lifetime(later, finished)
    assert energy.update(later, {"battery": 1.0}, finished, None) == {"battery": 1056.0}


def test_days_that_cant_be_read_come_from_the_lifetime_history() -> None:
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    later = D1 + timedelta(days=3)
    finished = {D1: {"battery": 10.0}, D1 + timedelta(days=1): None, D1 + timedelta(days=2): {"battery": 30.0}}
    assert energy.needs_lifetime(later, finished)
    # Without the lifetime history: nothing changes, the next read tries again.
    assert energy.update(later, {"battery": 1.0}, finished, None) == {"battery": 1000.0}
    assert energy.day == D1
    # With it: up to its figure where that is higher, never below the counters.
    assert energy.update(later, {"battery": 1.0}, finished, {"battery": 1051.0}) == {"battery": 1051.0}
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    assert energy.update(later, {"battery": 1.0}, finished, {"battery": 900.0}) == {"battery": 1006.0}


def test_a_long_gap_needs_the_lifetime_history() -> None:
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    later = D1 + timedelta(days=CATCH_UP_DAYS + 1)
    assert len(energy.missed_days(later)) == CATCH_UP_DAYS + 1
    assert energy.needs_lifetime(later, {D1: {"battery": 10.0}})
    assert energy.update(later, {"battery": 1.0}, {D1: {"battery": 10.0}}, {"battery": 1200.0}) == {"battery": 1200.0}


def test_saved_and_restored() -> None:
    energy = CloudEnergy()
    energy.update(D1, {"battery": 5.0}, {}, {"battery": 1000.0})
    restored = CloudEnergy()
    restored.restore(energy.as_dict())
    assert restored.as_dict() == energy.as_dict() and restored.day == D1
    # Nothing saved, or something unreadable: it starts again.
    for stored in ({}, {"day": "soon"}, {"day": None}):
        fresh = CloudEnergy()
        fresh.restore(stored)
        assert fresh.day is None and fresh.as_dict()["day"] is None
    fresh = CloudEnergy()
    fresh.restore({"day": "2026-12-16", "base": {"battery": "x", "grid": 2}, "today": None, "last": []})
    assert fresh.base == {"grid": 2.0} and fresh.today == {} and fresh.last == {}
