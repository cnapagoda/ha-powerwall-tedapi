"""One-off import of battery history from energy sensors the user picks
(for example Tesla Fleet's or Teslemetry's battery charged/discharged).

Copies their hourly statistics
into this Powerwall's battery energy statistics for the hours before their
own history starts. The imported hours are anchored to the first recorded
hour so the series joins without a jump, then everything is shifted so the
oldest imported hour starts at zero (the recorder measures the first period
against 0).
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.recorder.models import StatisticMetaData

# Our battery energy sensors (keys), each filled from a source the user picks.
KEYS = ("battery_energy_charged", "battery_energy_discharged")
EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
UNITS = {"energy": "kWh"}


def _refuse(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key,
                                  translation_placeholders=placeholders or None)


def _ts(value: Any) -> float:
    return value.timestamp() if isinstance(value, datetime) else float(value)


def plan(hass: HomeAssistant, target: str, source: str) -> dict[str, Any]:
    """Work out the rows to import (blocking: run in the recorder executor)."""
    from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
        get_metadata,
        statistics_during_period,
    )

    meta = get_metadata(hass, statistic_ids={target}).get(target)
    own = statistics_during_period(hass, EPOCH, None, {target}, "hour", UNITS, {"sum", "state"}).get(target)
    if meta is None or not own:
        raise _refuse("history_no_target", sensor=target)
    first = own[0]
    first_start = _ts(first["start"])
    src = statistics_during_period(hass, EPOCH, None, {source}, "hour", UNITS, {"change"}).get(source) or []
    if not src:
        raise _refuse("history_nothing_to_import", sensor=source)
    # Imported before (or the source is newer): our history already reaches
    # back to the source's first hour.
    if first_start <= _ts(src[0]["start"]):
        raise _refuse("history_already_imported", sensor=target)
    src = [r for r in src if _ts(r["start"]) < first_start]

    changes = [max(r.get("change") or 0.0, 0.0) for r in src]
    # Each row holds the totals at the END of its hour. Our first hour was
    # recorded against 0, so the last source hour ends at 0 (and the lifetime
    # counter at its value before our first hour); each earlier hour is the
    # next minus the energy of the next (sum(h) = sum(h+1) - change(h+1)).
    first_sum = float(first["sum"] or 0.0)
    total, state = 0.0, float(first["state"] or 0.0) - first_sum
    rows: list[dict[str, Any]] = []
    for r, c in zip(reversed(src), reversed(changes), strict=True):
        rows.append({"start": _ts(r["start"]), "sum": total, "state": state})
        total -= c
        state -= c
    rows.reverse()
    shift = round(changes[0] - rows[0]["sum"], 3)
    for row in rows:
        row["sum"] = round(row["sum"] + shift, 3)
        row["state"] = round(row["state"], 3)
    def iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, UTC).isoformat()

    return {
        "metadata": meta[1],
        "rows": rows,
        "first_start": first_start,
        "summary": {
            "source": source,
            "hours": len(rows),
            "kwh": round(sum(changes), 3),
            "from": iso(rows[0]["start"]),
            "to": iso(rows[-1]["start"]),
            "join": iso(first_start),
            "shift_kwh": shift,
            "lifetime_counter_at_start": rows[0]["state"],
            "negative_hours_skipped": sum(1 for r in src if (r.get("change") or 0) < 0),
        },
    }


async def async_import(hass: HomeAssistant, din: str | None, sources: dict[str, str],
                       dry_run: bool, net: bool = False) -> dict[str, Any]:
    """Plan (and unless dry_run, run) the import for both battery sensors:
    the gateway's counters, or with `net` the netted pair (battery_net.py)."""
    from homeassistant.helpers.recorder import get_instance  # noqa: PLC0415

    registry = er.async_get(hass)
    suffix = "_net" if net else ""
    targets = {key: registry.async_get_entity_id("sensor", DOMAIN, f"{din}_{key}{suffix}") for key in KEYS}
    if not all(targets.values()):
        raise _refuse("history_no_target", sensor=", ".join(k for k, v in targets.items() if not v))
    found = {key: target for key, target in targets.items() if target}
    instance = get_instance(hass)
    # One at a time, and the recorder has written an import before the next
    # is planned: a second call (a double submit) then finds the history
    # already imported instead of shifting the statistics again.
    lock: asyncio.Lock = hass.data.setdefault(f"{DOMAIN}_history_import_lock", asyncio.Lock())
    async with lock:
        result = await _async_import(hass, instance, targets, found, sources, dry_run=dry_run)
        if not dry_run:
            await instance.async_block_till_done()
    return result


async def _async_import(hass: HomeAssistant, instance: Any, targets: dict[str, Any], found: dict[str, str],
                        sources: dict[str, str], *, dry_run: bool) -> dict[str, Any]:
    from homeassistant.components.recorder.statistics import async_import_statistics  # noqa: PLC0415

    # Plan both first, so nothing is written unless both can be imported.
    plans = {key: await instance.async_add_executor_job(plan, hass, targets[key], sources[key])
             for key in KEYS}
    result: dict[str, Any] = {"dry_run": dry_run}
    for key, p in plans.items():
        result[key] = {"target": targets[key], **p["summary"]}
        if dry_run:
            continue
        unit = p["metadata"].get("unit_of_measurement") or "kWh"
        metadata: StatisticMetaData = {**p["metadata"], "source": "recorder"}  # type: ignore[typeddict-item]
        async_import_statistics(hass, metadata, [
            {"start": datetime.fromtimestamp(r["start"], UTC), "sum": r["sum"], "state": r["state"]}
            for r in p["rows"]
        ])
        instance.async_adjust_statistics(found[key], datetime.fromtimestamp(p["first_start"], UTC),
                                         p["summary"]["shift_kwh"], unit)
        result[key]["imported"] = True
    return result
