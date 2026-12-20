"""Battery economics: round-trip efficiency and the capacity trend.

Round-trip efficiency is the battery's lifetime energy out over its lifetime
energy in (the gateway's own counters).

The capacity trend keeps one sample a day: the day's mean full capacity per
pack (the system's full capacity over the number of packs, so it also covers
packs that aren't read one by one). A straight line through the samples gives
the fade per year and, when the line falls, the date it reaches the warranty
level (70 % of the rated 13.5 kWh). The gateway's capacity estimate moves with
temperature and with how deeply the battery cycles, so nothing is reported
until there are MIN_SAMPLES samples over at least MIN_DAYS days, and the date
is an estimate from a straight line, not a prediction of the battery.

A sudden drop is something else: one pack's full capacity falling by a
quarter from one day to the next (normal fade is 1 to 3 % a year). Each pack
has a baseline that follows it a day behind, so a drop isn't taken into it.

No Home Assistant imports: the arithmetic is tested on its own.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, TypeGuard

NOMINAL_PACK_KWH = 13.5
WARRANTY_SHARE = 0.7

# Efficiency needs this much energy through the battery to mean anything.
MIN_EFFICIENCY_KWH = 50.0

MIN_SAMPLES = 30
MIN_DAYS = 90
MAX_SAMPLES = 1500  # about four years of daily samples
# A projected date further away than this isn't reported.
MAX_PROJECTION_DAYS = 365 * 50

# A pack has dropped when its full capacity is this share below its baseline
# for DROP_READINGS readings in a row over at least DROP_SECONDS, and is back
# when it is within RECOVERED_SHARE of the baseline for as many readings.
DROP_SHARE = 0.25
RECOVERED_SHARE = 0.15
DROP_READINGS = 2
DROP_SECONDS = 15 * 60
# A baseline older than this says nothing about how fast the capacity fell.
DROP_BASELINE_DAYS = 2
# A pack that is no longer read is forgotten after this long.
DROP_FORGET_DAYS = 30


# What round_trip_efficiency() is based on, for the sensor's attributes.
EFFICIENCY_BASIS = "battery_side_lifetime"


def _number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def round_trip_efficiency(charged_kwh: Any, discharged_kwh: Any) -> float | None:
    """Lifetime energy out over energy in (%), or None with too little
    history. The energy still in the battery is ignored: over a lifetime of
    cycles it is a rounding error."""
    if not _number(charged_kwh) or not _number(discharged_kwh) or charged_kwh < MIN_EFFICIENCY_KWH:
        return None
    efficiency = discharged_kwh / charged_kwh * 100
    # Over 100 % the counters don't cover the same energy (solar charging the
    # battery on the DC side without counting as charge, say): unknown.
    return round(efficiency, 1) if efficiency <= 100 else None


def efficiency_basis(charged_kwh: Any, discharged_kwh: Any) -> dict[str, Any]:
    """What round_trip_efficiency() is based on, and why it is unknown when it
    is: the lifetime counters it divides, measured at the battery (so the
    Powerwall's conversion losses aren't in it)."""
    charged = round(float(charged_kwh), 1) if _number(charged_kwh) else None
    discharged = round(float(discharged_kwh), 1) if _number(discharged_kwh) else None
    if charged is None or discharged is None:
        reason = "no_counters"
    elif charged_kwh < MIN_EFFICIENCY_KWH:
        reason = "not_enough_history"
    elif discharged_kwh > charged_kwh:
        reason = "counters_disagree"
    else:
        reason = None
    return {"basis": EFFICIENCY_BASIS, "charged_kwh": charged, "discharged_kwh": discharged,
            "min_charged_kwh": MIN_EFFICIENCY_KWH, "unknown_reason": reason}


class CapacityTrend:
    """Daily samples of the full capacity per pack, and the line through them."""

    def __init__(self) -> None:
        # Finished days: (day ordinal, mean kWh per pack), oldest first.
        self.samples: list[tuple[int, float]] = []
        self.packs: int | None = None
        # Today so far.
        self.day: int | None = None
        self._sum = 0.0
        self._count = 0
        # A pack count that differs from self.packs, and the day it was first
        # seen: readings with it are skipped until it has lasted into a later
        # day, so one odd read (the gateway's config not answering, a pack
        # missing from one poll) doesn't throw the history away.
        self.pending: tuple[int, int] | None = None

    def update(self, day: date, kwh_per_pack: Any, packs: int) -> None:
        """One reading of the full capacity per pack on `day` (local date)."""
        if not _number(kwh_per_pack) or kwh_per_pack <= 0 or packs <= 0:
            return
        ordinal = day.toordinal()
        if self.packs is not None and packs != self.packs:
            if self.pending is None or self.pending[0] != packs:
                self.pending = (packs, ordinal)
            if ordinal <= self.pending[1]:
                return
            # The new count lasted into a later day: a pack was added or
            # removed. The average per pack jumps, so the earlier samples no
            # longer describe this battery.
            self.samples, self.day, self._sum, self._count = [], None, 0.0, 0
        self.pending = None
        self.packs = packs
        if self.day is not None and ordinal != self.day:
            self._finish_day()
        self.day = ordinal
        self._sum += float(kwh_per_pack)
        self._count += 1

    def _finish_day(self) -> None:
        if self.day is not None and self._count:
            self.samples.append((self.day, self._sum / self._count))
            self.samples = self.samples[-MAX_SAMPLES:]
        self._sum, self._count = 0.0, 0

    def _points(self) -> list[tuple[int, float]]:
        points = list(self.samples)
        if self.day is not None and self._count and (not points or points[-1][0] != self.day):
            points.append((self.day, self._sum / self._count))
        return points

    def summary(self) -> dict[str, Any]:
        """{"samples", "days", and once there is enough history:
        "kwh_per_year" (negative while the capacity falls), "pct_per_year" (of
        the rated capacity), "fit_kwh" (the line's value today) and
        "warranty_date" (None unless the line falls and reaches it)}."""
        points = self._points()
        days = points[-1][0] - points[0][0] if points else 0
        result: dict[str, Any] = {"samples": len(points), "days": days, "kwh_per_year": None,
                                  "pct_per_year": None, "fit_kwh": None, "warranty_date": None}
        if len(points) < MIN_SAMPLES or days < MIN_DAYS:
            return result
        n = len(points)
        mean_x = sum(x for x, _ in points) / n
        mean_y = sum(y for _, y in points) / n
        # Never zero: the samples span at least MIN_DAYS days.
        spread = sum((x - mean_x) ** 2 for x, _ in points)
        slope = sum((x - mean_x) * (y - mean_y) for x, y in points) / spread  # kWh per day
        last_x = points[-1][0]
        fit = mean_y + slope * (last_x - mean_x)
        result["kwh_per_year"] = round(slope * 365.25, 3)
        result["pct_per_year"] = round(slope * 365.25 / NOMINAL_PACK_KWH * 100, 2)
        result["fit_kwh"] = round(fit, 2)
        warranty = NOMINAL_PACK_KWH * WARRANTY_SHARE
        if fit <= warranty:
            result["warranty_date"] = date.fromordinal(last_x)
        elif slope < 0:
            days_left = (warranty - fit) / slope
            if days_left <= MAX_PROJECTION_DAYS:
                result["warranty_date"] = date.fromordinal(last_x) + timedelta(days=round(days_left))
        return result

    def as_dict(self) -> dict[str, Any]:
        return {"samples": [[x, round(y, 4)] for x, y in self.samples], "packs": self.packs,
                "day": self.day, "sum": self._sum, "count": self._count,
                "pending": list(self.pending) if self.pending else None}

    def restore(self, stored: dict[str, Any]) -> None:
        if not isinstance(stored, dict):
            return
        samples = stored.get("samples")
        if isinstance(samples, list):
            self.samples = [(int(s[0]), float(s[1])) for s in samples
                            if isinstance(s, (list, tuple)) and len(s) == 2
                            and _number(s[0]) and _number(s[1])][-MAX_SAMPLES:]
        packs = stored.get("packs")
        self.packs = int(packs) if _number(packs) and packs > 0 else None
        day, total, count = stored.get("day"), stored.get("sum"), stored.get("count")
        if _number(day) and _number(total) and _number(count) and count > 0:
            self.day, self._sum, self._count = int(day), float(total), int(count)
        pending = stored.get("pending")
        if isinstance(pending, (list, tuple)) and len(pending) == 2 and all(_number(v) for v in pending):
            self.pending = (int(pending[0]), int(pending[1]))


class CapacityDrops:
    """Packs whose full capacity fell suddenly, by serial number."""

    def __init__(self) -> None:
        # serial -> {"baseline": kWh, "day": the day of the last normal
        # reading, "peak": that day's highest, "seen": the day of the last
        # reading, "low" / "low_since": low readings in a row and the first
        # one's time, "ok": readings back near the baseline in a row,
        # "drop": {"from", "to", "since"} while dropped}.
        self.packs: dict[str, dict[str, Any]] = {}

    def update(self, when: datetime, full_kwh: dict[str, Any]) -> None:
        """One reading of every pack's full capacity (kWh) at `when` (local
        time). A pack without a value is skipped; one that is new starts its
        own baseline, so a replaced pack isn't compared with the old one."""
        today, now = when.date().toordinal(), when.timestamp()
        for serial, value in full_kwh.items():
            if not _number(value) or value <= 0:
                continue
            kwh = float(value)
            pack = self.packs.get(serial)
            if pack is None:
                self.packs[serial] = self._new(kwh, today)
            else:
                pack["seen"] = today
                self._reading(pack, today, now, kwh)
        for serial in [sn for sn, pack in self.packs.items()
                       if sn not in full_kwh and today - pack["seen"] > DROP_FORGET_DAYS]:
            del self.packs[serial]

    @staticmethod
    def _new(kwh: float, today: int) -> dict[str, Any]:
        return {"baseline": kwh, "day": today, "peak": kwh, "seen": today, "low": 0, "low_since": None,
                "ok": 0, "drop": None}

    @staticmethod
    def _reading(pack: dict[str, Any], today: int, now: float, kwh: float) -> None:
        baseline = pack["baseline"]
        if pack["drop"] is not None:
            # Dropped: the baseline waits where it was.
            pack["ok"] = pack["ok"] + 1 if kwh >= baseline * (1 - RECOVERED_SHARE) else 0
            if pack["ok"] >= DROP_READINGS:
                pack.update(drop=None, ok=0, low=0, low_since=None, day=today, peak=kwh)
            return
        if kwh <= baseline * (1 - DROP_SHARE):
            if today - pack["day"] > DROP_BASELINE_DAYS:
                # Not read for days: start over from what it is now.
                pack.update(baseline=kwh, day=today, peak=kwh, low=0, low_since=None)
                return
            if not pack["low"]:
                pack["low_since"] = now
            pack["low"] += 1
            if pack["low"] >= DROP_READINGS and now - pack["low_since"] >= DROP_SECONDS:
                pack.update(drop={"from": round(baseline, 2), "to": round(kwh, 2), "since": now}, ok=0)
            return
        pack.update(low=0, low_since=None)
        if today != pack["day"]:
            # A new day: the baseline is the last day's highest reading.
            pack.update(baseline=pack["peak"], day=today, peak=kwh)
        else:
            pack["peak"] = max(pack["peak"], kwh)

    def dropped(self) -> dict[str, dict[str, Any]]:
        """{serial: {"from": kWh before, "to": kWh when it was noticed,
        "since": timestamp}} for the packs that have dropped."""
        return {serial: dict(pack["drop"]) for serial, pack in self.packs.items() if pack["drop"] is not None}

    def as_dict(self) -> dict[str, Any]:
        return {serial: {**pack, "drop": dict(pack["drop"]) if pack["drop"] else None}
                for serial, pack in self.packs.items()}

    def restore(self, stored: dict[str, Any]) -> None:
        if not isinstance(stored, dict):
            return
        for serial, saved in stored.items():
            if not isinstance(saved, dict) or not all(
                    _number(saved.get(key)) and saved[key] > 0 for key in ("baseline", "day", "peak", "seen")):
                continue
            pack = self._new(float(saved["baseline"]), int(saved["day"]))
            pack.update(peak=float(saved["peak"]), seen=int(saved["seen"]))
            low, since = saved.get("low"), saved.get("low_since")
            if _number(low) and low > 0 and _number(since):
                pack.update(low=int(low), low_since=float(since))
            drop = saved.get("drop")
            if isinstance(drop, dict) and all(_number(drop.get(key)) for key in ("from", "to", "since")):
                pack["drop"] = {key: float(drop[key]) for key in ("from", "to", "since")}
            self.packs[str(serial)] = pack
