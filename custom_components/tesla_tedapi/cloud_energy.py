"""Lifetime energy from Tesla's cloud history, grown by its day totals.

Tesla's lifetime history comes in 4-hour entries (on some sites one per year),
and nets the energy that went both ways within each entry. On a Powerwall 3
checked in December 2026, its battery and grid totals for the year were 3-5 %
below the same year's figures from the finer histories; sites that cycle more
lose more (20-25 % reported elsewhere). The day history nets in 5-minute
windows only, as the Tesla app's day view does.

So the counters start once from the lifetime history (less today's energy, so
they continue from the figure shown before), and then grow by each finished
day's own total, read again after midnight. Today's energy so far is added on
top, and a counter never goes back. Days missed while Home Assistant was down
are read one by one, up to CATCH_UP_DAYS; past that, or when one of them can't
be read, the counters move up to the lifetime history's figure where it is
higher. The state survives restarts.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, TypeGuard

# Missed days read one by one after a gap; a longer gap uses the lifetime history.
CATCH_UP_DAYS = 7


def _number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _add(a: dict[str, float], b: dict[str, float]) -> dict[str, float]:
    return {key: a.get(key, 0.0) + b.get(key, 0.0) for key in a.keys() | b.keys()}


def _kwh(values: Any) -> dict[str, float]:
    return ({str(k): float(v) for k, v in values.items() if _number(v)} if isinstance(values, dict) else {})


class CloudEnergy:
    def __init__(self) -> None:
        self.day: date | None = None  # the day `today` is for
        self.base: dict[str, float] = {}  # every day before it (kWh)
        self.today: dict[str, float] = {}  # its totals so far
        self.last: dict[str, float] = {}  # the counters last given

    def missed_days(self, day: date) -> list[date]:
        """The finished days to read once the day history is for `day`: the
        day last seen up to the one before `day`. [] for the same day, an
        earlier one, or before the counters started."""
        if self.day is None or day <= self.day:
            return []
        return [self.day + timedelta(days=n) for n in range((day - self.day).days)]

    def needs_lifetime(self, day: date, finished: dict[date, dict[str, float] | None]) -> bool:
        """Whether this read needs the lifetime history: to start, or for
        missed days that weren't read (more than CATCH_UP_DAYS, or a read
        failed). The day last seen needs none: its last totals stand in."""
        if self.day is None:
            return True
        missed = self.missed_days(day)
        return len(missed) > CATCH_UP_DAYS or any(finished.get(d) is None for d in missed[1:])

    def update(self, day: date, today: dict[str, float], finished: dict[date, dict[str, float] | None],
               lifetime: dict[str, float] | None) -> dict[str, float] | None:
        """One read: `today` is the day history's totals for `day`, `finished`
        each missed day's own totals (None: not read) and `lifetime` the
        lifetime history's (None: not read). Returns the counters; None
        before they can start."""
        if self.day is None:
            if lifetime is None:
                return None
            self.base = {key: max(0.0, value - today.get(key, 0.0)) for key, value in lifetime.items()}
        elif day < self.day:
            return dict(self.last)  # an answer for an earlier day: nothing new
        elif day > self.day:
            missed = self.missed_days(day)
            base = _add(self.base, finished.get(missed[0]) or self.today)
            rest = [finished.get(d) for d in missed[1:]]
            if len(missed) <= CATCH_UP_DAYS and all(totals is not None for totals in rest):
                for totals in rest:
                    base = _add(base, totals or {})
            elif lifetime is not None:
                base = {key: max(base.get(key, 0.0), lifetime.get(key, 0.0) - today.get(key, 0.0))
                        for key in base.keys() | lifetime.keys()}
            else:
                return dict(self.last)  # try again on the next read
            self.base = base
        self.day, self.today = day, dict(today)
        counters = _add(self.base, today)
        self.last = {key: round(max(value, self.last.get(key, 0.0)), 3) for key, value in counters.items()}
        return dict(self.last)

    def as_dict(self) -> dict[str, Any]:
        return {"day": self.day.isoformat() if self.day else None, "base": dict(self.base),
                "today": dict(self.today), "last": dict(self.last)}

    def restore(self, stored: dict[str, Any]) -> None:
        try:
            day = date.fromisoformat(str(stored.get("day")))
        except ValueError:
            return
        self.day = day
        self.base, self.today, self.last = (_kwh(stored.get(key)) for key in ("base", "today", "last"))
