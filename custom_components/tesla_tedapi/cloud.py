"""Cloud backups for settings: one per Tesla API, tried in the chosen order.

Each backup keeps its own client, cache, failure count and hourly check, so one
that stops working is reported (and skipped for reads) while the other keeps
the settings working. A failure while Tesla's server can't be reached (the
internet connection is down) is not counted: it says nothing about the sign-in."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, tzinfo
import logging
import os
import threading
import time
from typing import Any, TypeGuard

import aiohttp
from aiopytedapi import SiteLimits, cloud as tesla
from aiopytedapi.models import EXPORT_LIMIT_KEY, IMPORT_LIMIT_KEY
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .client import wait_for
from .const import (
    APP_HIDDEN_PCT,
    AUTH_FILE,
    BACKEND_FLEET,
    BACKEND_OWNER,
    CLOUD_AUTH_FAILURES,
    CLOUD_LIVE_SECONDS_OWNER,
    OWNER_RENEW_RETRY_SECONDS,
    OWNER_RENEW_SECONDS,
    SITE_FILE,
)

_LOGGER = logging.getLogger(__name__)

LABELS = {BACKEND_OWNER: "Owner API", BACKEND_FLEET: "Tesla Fleet"}
# How long the reachability check waits for Tesla's server.
PROBE_TIMEOUT = 5
# A client given up is closed this long afterwards: longer than any request
# still running through it takes.
CLIENT_CLOSE_SECONDS = 120


async def async_reachable(hass: HomeAssistant, url: str) -> bool:
    """Whether the server at url answers at all, asked through Home
    Assistant's web session. Any HTTP answer below 500 counts, even a
    refusal; a connection error, a timeout or a server error means it can't
    be asked right now."""
    session = async_get_clientsession(hass)
    try:
        async with session.head(url, timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT),
                                allow_redirects=False) as response:
            return response.status < 500
    except (aiohttp.ClientError, TimeoutError, OSError):
        return False


def reachable(hass: HomeAssistant, url: str) -> bool:
    """async_reachable for the worker threads the cloud backups run in. On
    the event loop itself (nothing to wait from) the server counts as
    reachable, so the failure is counted."""
    try:
        return bool(wait_for(hass, async_reachable(hass, url), PROBE_TIMEOUT + 2))
    except TimeoutError:
        return False
    except RuntimeError:
        return True


@dataclass(eq=False)
class CloudBackend:
    """One cloud backup. factory builds its settings client (executor);
    writable() is false when it can read but not change settings."""

    name: str
    factory: Callable[[], Any]
    writable: Callable[[], bool] = lambda: True
    # The server it talks to, checked when a login or read fails (None: not
    # checked, every failure counts).
    server: Callable[[], str | None] = lambda: None
    client: Any = None
    failures: int = 0
    # The last failure came while its server couldn't be reached.
    offline: bool = False
    last_ok: datetime | None = None
    # (monotonic time, settings) of the last read, good or failed.
    cache: tuple[float, dict[str, Any]] | None = None
    check_at: float | None = None
    # The repair currently shown for it (its translation key), if any.
    issue: str | None = None
    # Storm Watch and other cloud-only values: (monotonic time, values), read
    # at most every extras_seconds.
    extras: tuple[float, dict[str, Any]] | None = None
    extras_seconds: float = 0
    # How often the live status is read at most: every minute through the
    # Fleet API (Teslemetry or the user's own app), every 5 minutes through
    # the rate-limited Owner API.
    live_seconds: float = CLOUD_LIVE_SECONDS_OWNER
    # The site's live status: (monotonic time, values), read only when it is
    # needed (Wall Connectors, cloud readings) and at most every
    # CLOUD_LIVE_SECONDS_*.
    live: tuple[float, dict[str, Any]] | None = None
    # The site's energy history (period -> aiopytedapi SiteHistory): (monotonic
    # time, histories), read only without the gateway's counters and at most
    # every CLOUD_HISTORY_SECONDS.
    history: tuple[float, dict[str, Any]] | None = None
    # Cloud only: Tesla's own backup time estimate (hours, None when it gave
    # none) and its backup history (None when it gave none), each with the
    # monotonic time of the read, good or failed.
    backup_time: tuple[float, float | None] | None = None
    outages: tuple[float, dict[str, Any] | None] | None = None
    # Tesla's VPP programs answer (None when it gave none), with the monotonic
    # time of the read; vpp_unsupported once it answered HTTP 404 (the Fleet
    # API has no such endpoint): not asked again until a reload.
    vpp: tuple[float, dict[str, Any] | None] | None = None
    vpp_unsupported: bool = False
    # The Tesla app's own day figures (None when it gave none), with the
    # monotonic time of the read, and of the last read of the day before's;
    # a history kind it answered HTTP 404 for isn't asked for again until a
    # reload.
    figures: tuple[float, dict[str, Any] | None] | None = None
    figures_yesterday_at: float | None = None
    figures_unsupported: set[str] = field(default_factory=set)
    # Wall Connector charging today (None when it gave none), with the
    # monotonic time of the read; not asked again once it answered HTTP 404.
    charging: tuple[float, dict[str, Any] | None] | None = None
    charging_unsupported: bool = False
    # When that live status was read (UTC).
    live_at: datetime | None = None
    # That live status had no usable grid state (see CLOUD_GRID_RETRY_SECONDS).
    live_no_grid: bool = False
    # The name shown for it, when it isn't the backend's own (Teslemetry).
    display: str | None = None
    # For the reachability check (Home Assistant's web session); without it
    # every failure counts.
    hass: HomeAssistant | None = None
    # One sign-in at a time: readings and commands run in different threads,
    # and two that start together would each sign in (a second refresh can
    # make the first one's token invalid).
    _signing_in: threading.Lock = field(default_factory=threading.Lock, repr=False)
    # Clients given up (drop), each with the monotonic time: closed only
    # after CLIENT_CLOSE_SECONDS, as a request in another thread may still
    # be using one.
    _retired: list[tuple[float, Any]] = field(default_factory=list, repr=False)

    @property
    def label(self) -> str:
        return self.display or LABELS.get(self.name, self.name)

    @property
    def failing(self) -> bool:
        """Failed often enough that its repair is up."""
        return self.failures >= CLOUD_AUTH_FAILURES

    @property
    def ok(self) -> bool:
        """Proven by a real read (not just "no failures yet")."""
        return self.failures == 0 and self.last_ok is not None and not self.offline

    def note_ok(self, now: datetime) -> None:
        """A read or write that worked."""
        if self.offline:
            _LOGGER.info("%s answers again", self.label)
        self.failures, self.last_ok, self.offline = 0, now, False

    def note_failure(self) -> None:
        """A login or read that failed (blocking: checks the server). Counted
        toward the sign-in repair only while the server can be reached: during
        an internet outage the sign-in may well still be good."""
        url = self.server()
        if url and self.hass is not None and not reachable(self.hass, url):
            if not self.offline:
                _LOGGER.info("%s can't be reached (is the internet connection down?); "
                             "not counted as a sign-in problem", self.label)
            self.offline = True
            return
        self.offline = False
        self.failures += 1

    def get_client(self) -> Any:
        with self._signing_in:
            if self.client is None:
                try:
                    self.client = self.factory()
                except Exception:
                    self.note_failure()
                    raise
                # A login alone doesn't reset failures: only a read that returns
                # data does (the Owner API can log in, then reject reads).
            client = self.client
            renew = getattr(client, "renew_token", None)
            if renew is not None:
                renew()
            due = self._take_retired(now=False)
        self._close(due)
        return client

    def drop(self, *, now: bool = False) -> None:
        """Make a new client next time (e.g. log in again). The old one is
        closed later: a write in another thread may be in the middle of a
        request through it. now: close it (and any given up before) at once,
        when the entry unloads."""
        with self._signing_in:
            client, self.client = self.client, None
            if client is not None:
                self._retired.append((time.monotonic(), client))
            due = self._take_retired(now=now)
        self._close(due)

    def _take_retired(self, *, now: bool) -> list[Any]:
        """The clients given up long enough ago to close (all of them: now)."""
        at = time.monotonic()
        due = [client for since, client in self._retired if now or at - since >= CLIENT_CLOSE_SECONDS]
        self._retired = [(since, client) for since, client in self._retired
                         if not (now or at - since >= CLIENT_CLOSE_SECONDS)]
        return due

    @staticmethod
    def _close(clients: list[Any]) -> None:
        for client in clients:
            close = getattr(client, "close", None)
            if close is not None:
                close()


def site_extras(info: dict[str, Any], user_settings: dict[str, Any], components: dict[str, Any],
                live: dict[str, Any]) -> dict[str, Any]:
    """Cloud-only site values: Storm Watch, grid services and the off-grid
    vehicle charging reserve (None when Tesla doesn't report them)."""
    return {
        "storm_watch_capable": components.get("storm_mode_capable"),
        "storm_watch": user_settings.get("storm_mode_enabled"),
        "storm_active": live.get("storm_mode_active"),
        "grid_services_enabled": components.get("grid_services_enabled"),
        "grid_services_active": live.get("grid_services_active"),
        # Shown whenever Tesla reports grid services at all, also with
        # grid_services_enabled false: a VPP event can run on such a site (#62).
        "grid_services_reported": (components.get("grid_services_enabled") is True
                                   or isinstance(live.get("grid_services_active"), bool)
                                   or _number(live.get("grid_services_power"))),
        "off_grid_reserve_supported": components.get("off_grid_vehicle_charging_reserve_supported"),
        "off_grid_reserve": info.get("off_grid_vehicle_charging_reserve_percent"),
        # How many Wall Connectors the site has (None without any): their
        # readings are only fetched when there is one.
        "wall_connectors": len(_dicts(components.get("wall_connectors"))
                               or _dicts(live.get("wall_connectors"))) or None,
        # What else the site info has, for an entry without the gateway
        # (cloud only): its firmware, the rated battery capacity, the site
        # limits an installer set, and three states the Tesla app shows. The
        # *_reported flags say the site gives the value at all.
        "firmware_version": version if isinstance(version := info.get("version"), str) and version else None,
        "nameplate_energy_wh": nameplate if _number(nameplate := info.get("nameplate_energy")) and nameplate > 0
        else None,
        "vpp_backup_reserve": vpp if _number(vpp := info.get("vpp_backup_reserve_percent")) else None,
        "vpp_backup_reserve_reported": _number(info.get("vpp_backup_reserve_percent")),
        "backup_capable": capable if isinstance(capable := live.get("backup_capable"), bool) else None,
        "backup_capable_reported": isinstance(live.get("backup_capable"), bool),
        "permission_to_operate": (pto := _permission(info, components)),
        "permission_to_operate_reported": pto is not None,
        "site_limits": (SiteLimits.from_site_info(info).to_dict()
                        if any(key in info for key in (IMPORT_LIMIT_KEY, EXPORT_LIMIT_KEY)) else None),
    }


def _permission(info: dict[str, Any], components: dict[str, Any]) -> bool | None:
    """Whether the site has its permission to operate (commissioned, allowed
    to export). Tesla has reported it under a few names; None when absent."""
    for key in ("permission_to_export", "permission_to_operate", "pto"):
        for source in (info, components):
            value = source.get(key)
            if isinstance(value, bool):
                return value
    return None


def nameplate_readings(readings: dict[str, Any], nameplate_wh: Any) -> dict[str, Any]:
    """Capacity figures from the rated capacity (site info's nameplate_energy)
    for a site whose live status gives none: the full capacity as rated, and
    the remaining and usable energy from the battery level, on the gateway's
    scale (the app hides the bottom APP_HIDDEN_PCT). Estimates: a rated
    capacity doesn't fall with age. {} without a nameplate."""
    if not _number(nameplate_wh) or nameplate_wh <= 0:
        return {}
    full = round(float(nameplate_wh) / 1000, 2)
    values: dict[str, Any] = {"battery_full_kwh": full}
    level = readings.get("battery_level")
    if _number(level):
        usable = round(full * level * (100 - APP_HIDDEN_PCT) / 10000, 2)
        values["battery_usable_kwh"] = usable
        values["battery_remaining_kwh"] = round(usable + full * APP_HIDDEN_PCT / 100, 2)
        home = readings.get("home_power")
        if home and home > 0:
            values["backup_hours"] = round(usable * 1000 / home, 2)
    return values


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _seconds(value: Any) -> float | None:
    """A time or a duration as Tesla sends it: {"seconds": n} or a number."""
    if isinstance(value, dict):
        value = value.get("seconds")
    return float(value) if _number(value) else None


def charging_day(answer: Any, day: date, zone: Any) -> dict[str, Any] | None:
    """What the site's Wall Connectors charged on `day` (the site's time
    zone), from Tesla's charge history (telemetry_history, kind charge): the
    energy of the charge sessions that started that day, how many there were
    and the last one. None when the answer has no session list. The fields
    are those of Tesla's API description (charge_start_time, charge_duration,
    energy_added_wh); not yet seen from a real Wall Connector."""
    if isinstance(answer, dict):
        inner = answer.get("response")
        answer = inner if isinstance(inner, dict) else answer
        if "charge_history" not in answer:
            return None
        # Tesla answers null for a site without charge sessions.
        answer = answer["charge_history"] or []
    if not isinstance(answer, (list, tuple)):
        return None
    tz = _site_zone(zone)
    sessions: list[tuple[float, float, float | None]] = []
    for item in (item for item in answer if isinstance(item, dict)):
        started, energy = _seconds(item.get("charge_start_time")), item.get("energy_added_wh")
        if started is None or not _number(energy) or energy < 0:
            continue
        try:
            if datetime.fromtimestamp(started, tz).date() != day:
                continue
        except (OverflowError, OSError, ValueError):
            continue
        sessions.append((started, float(energy), _seconds(item.get("charge_duration"))))
    last = max(sessions, default=None)
    return {
        "day": day,
        "energy_kwh": round(sum(energy for _, energy, _ in sessions) / 1000, 3),
        "sessions": len(sessions),
        "last_start": datetime.fromtimestamp(last[0], tz).isoformat() if last else None,
        "last_energy_kwh": round(last[1] / 1000, 3) if last else None,
        "last_seconds": last[2] if last else None,
    }


def wall_connectors(live: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{DIN: {"power" (W), "state", "fault_state", "vin"}} from the site's
    live status. The states are Tesla's own numbers, passed on as they are;
    vin is the plugged-in vehicle's, "disconnected" without one, None when
    the site doesn't report it."""
    found: dict[str, dict[str, Any]] = {}
    for item in _dicts((live or {}).get("wall_connectors")):
        din = str(item.get("din") or "")
        if not din:
            continue
        vin = item.get("vin")
        vehicle = vin if isinstance(vin, str) and vin else ("disconnected" if "vin" in item else None)
        power = item.get("wall_connector_power")
        state, fault = item.get("wall_connector_state"), item.get("wall_connector_fault_state")
        found[din] = {
            "power": round(float(power), 1) if _number(power) else None,
            "state": int(state) if _number(state) else None,
            "fault_state": int(fault) if _number(fault) else None,
            "vin": vehicle,
        }
    return found


# The energy history Tesla's cloud keeps (calendar_history, kind energy),
# summed by aiopytedapi (SiteHistory.energy_totals, ENERGY_TOTAL_FIELDS). The
# six lifetime counters and the seven flows carry the local sensors' keys, so
# an entry without the gateway's counters (cloud only, or a signed connection
# without the customer login) gets the same entities from the cloud. Grid
# services and a generator are the cloud's alone; the generator's total is
# renamed to the sensor's key.
HISTORY_RENAMES = {"generator_energy_exported": "generator_energy_produced"}
# The energy keys the cloud alone has (no gateway counter).
CLOUD_ENERGY_EXTRAS = ("grid_services_energy_imported", "grid_services_energy_exported", "generator_energy_produced")


def history_totals(history: Any) -> dict[str, float]:
    """The energy keys of one history answer (kWh, 3 decimals); every key,
    0.0 without an energy history or when no entry has its fields."""
    totals = (history.energy_totals() if isinstance(history, tesla.SiteHistory) and history.kind == "energy"
              else {})
    return {HISTORY_RENAMES.get(key, key): round(totals.get(key, 0.0), 3) for key in tesla.ENERGY_TOTAL_FIELDS}


def history_day(history: Any) -> date | None:
    """The day a day history is for (its first entry's), None without one."""
    return history.day if isinstance(history, tesla.SiteHistory) else None


def _site_zone(zone: Any) -> tzinfo:
    """The site's time zone, Home Assistant's when the site gives none Python knows."""
    return (dt_util.get_time_zone(zone) if isinstance(zone, str) and zone else None) or dt_util.get_default_time_zone()


def day_bounds(day: date, zone: Any) -> tuple[datetime, datetime]:
    """The start and the last second of `day` in the site's time zone, Home
    Assistant's when the site gives none Python knows."""
    tz = _site_zone(zone)
    return datetime.combine(day, dt_time.min, tz), datetime.combine(day, dt_time(23, 59, 59), tz)


def site_today(zone: Any) -> date:
    """Today's date in the site's time zone (as day_bounds)."""
    return dt_util.now(_site_zone(zone)).date()


# The Tesla app's own figures for one day (Impact), from calendar_history:
# kind self_consumption gives the shares of the home's energy that came from
# solar and from the battery (Self-Powered, whole per cent), kind savings
# Tesla's estimate of the day's energy value from the rate plan set in the
# app (Energy Value, an amount in that plan's currency; its `cost` field isn't
# understood and isn't used). Checked against the app on a Powerwall 3 in
# December 2026.
APP_FIGURE_KINDS = ("self_consumption", "savings")


def _day_entries(entries: Any) -> list[tuple[date, dict[str, Any]]]:
    """A day history's entries with the day each is for (its timestamp's
    date, in the offset Tesla gave it), the ones without one left out."""
    found = []
    for entry in _dicts(entries):
        stamp = entry.get("timestamp")
        parsed = dt_util.parse_datetime(stamp) if isinstance(stamp, str) else None
        if parsed is not None:
            found.append((parsed.date(), entry))
    return found


def self_powered(answer: Any) -> dict[str, Any] | None:
    """One day's Self-Powered shares from a self_consumption answer: `solar`
    and `battery` as Tesla gives them, and their sum. The last entry counts
    (a day read has one); None without a usable one."""
    for day, entry in reversed(_day_entries(answer.get("time_series") if isinstance(answer, dict) else None)):
        solar, battery = entry.get("solar"), entry.get("battery")
        if _number(solar) and _number(battery):
            return {"day": day, "solar": solar, "battery": battery, "self_powered": solar + battery,
                    "grid": max(0, 100 - solar - battery)}
    return None


def energy_value(answer: Any) -> dict[str, Any] | None:
    """One day's Energy Value from a savings answer, whose entries are the
    `response` itself (the Owner API) or its time_series. None without a
    usable entry."""
    entries = answer.get("response") if isinstance(answer, dict) else None
    if isinstance(entries, dict):
        entries = entries.get("time_series")
    for day, entry in reversed(_day_entries(entries)):
        if _number(value := entry.get("value")):
            return {"day": day, "value": round(float(value), 2)}
    return None


# The six lifetime counters the gateway has too, and the seven flows.
ENERGY_KEYS = ("grid_energy_imported", "grid_energy_exported", "battery_energy_charged",
               "battery_energy_discharged", "solar_energy_produced", "home_energy_consumed")
FLOW_KEYS = ("solar_to_home", "solar_to_battery", "solar_to_grid", "battery_to_home", "battery_to_grid",
             "grid_to_home", "grid_to_battery")


def energy_history(day: date | None, today: dict[str, float], counters: dict[str, float]) -> dict[str, Any]:
    """What the cloud's history gives the readings: the six counters and the
    cloud's own keys as "energy" (lifetime: CloudEnergy's counters) and
    "energy_today" (the day history's totals), the flows (lifetime), and the
    day the today figures are for (None when Tesla gave no entry)."""
    keys = (*ENERGY_KEYS, *CLOUD_ENERGY_EXTRAS)
    return {
        "energy": {key: counters.get(key, 0.0) for key in keys},
        "energy_today": {key: today.get(key, 0.0) for key in keys},
        "energy_day": day,
        "flows": {key: counters.get(key, 0.0) for key in FLOW_KEYS},
    }


# Readings the site's live status can stand in for: ours -> Tesla's. The
# signs match the gateway's (battery + discharging, grid + importing), and
# percentage_charged is on the Tesla app's scale, like Battery level.
LIVE_READINGS = {
    "solar_power": "solar_power",
    "battery_power": "battery_power",
    "grid_power": "grid_power",
    "home_power": "load_power",
    "battery_level": "percentage_charged",
}
# The battery's energy in the live status (Wh), on the gateway's own scale:
# the nominal energy remaining and the full pack energy. Ours (kWh) -> Tesla's.
LIVE_ENERGY = {"battery_remaining_kwh": "energy_left", "battery_full_kwh": "total_pack_energy"}


def backup_hours(answer: Any) -> float | None:
    """Tesla's own estimate of how long the battery lasts in an outage
    (backup_time_remaining), in hours. None when the answer has none."""
    hours = answer.get("time_remaining_hours") if isinstance(answer, dict) else None
    return round(float(hours), 2) if _number(hours) and hours >= 0 else None


def outage_history(answer: Any, now: datetime) -> dict[str, Any] | None:
    """Tesla's backup history (calendar_history, kind backup) as the outage
    sensors read it, like OutageTracker.summary. Each event is a time the
    site ran off-grid, "Go off-grid" included: Tesla doesn't say which.
    `duration` is in milliseconds (Tesla's documentation says seconds). The
    month's figures count the events that started in it. None when the answer
    has no event list."""
    events = answer.get("events") if isinstance(answer, dict) else None
    if not isinstance(events, list):
        return None
    runs: list[tuple[datetime, float]] = []
    for event in _dicts(events):
        stamp, duration = event.get("timestamp"), event.get("duration")
        start = dt_util.parse_datetime(stamp) if isinstance(stamp, str) else None
        if start is not None and start.tzinfo is not None and _number(duration) and duration >= 0:
            runs.append((dt_util.as_utc(start), duration / 1000))
    month = dt_util.as_local(now).strftime("%Y-%m")
    this_month = [seconds for start, seconds in runs if dt_util.as_local(start).strftime("%Y-%m") == month]
    last = max(runs, default=None)
    total = answer.get("total_events")
    return {
        "ongoing": False,
        "last_start": last[0] if last else None,
        "last_end": last[0] + timedelta(seconds=last[1]) if last else None,
        "last_duration": last[1] if last else None,
        "month": month,
        "month_count": len(this_month),
        "month_seconds": sum(this_month),
        "total_count": int(total) if _number(total) else len(runs),
        "source": "cloud",
    }


def _live_timestamp(live: dict[str, Any]) -> datetime | None:
    stamp = (live or {}).get("timestamp")
    if isinstance(stamp, str):
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            return parsed
    return None


def live_time(live: dict[str, Any], read_at: datetime) -> datetime:
    """The time the live status is for, bounded by when it was read."""
    return min(_live_timestamp(live) or read_at, read_at)


GRID_ISLAND_STATES = {
    "on_grid": "UP",
    "off_grid": "DOWN",  # Older Owner API response.
    "off_grid_intentional": "DOWN",
    "off_grid_unintentional": "DOWN",
}


def shown_grid_status(data: dict[str, Any]) -> str | None:
    """The gateway's grid status, or the cloud's while the gateway can't be reached."""
    return data.get("grid_status") if data.get("local_ok") else data.get("cloud_grid_status")


def live_grid_status(
    live: dict[str, Any], read_at: datetime, now: datetime, max_age: timedelta,
) -> tuple[str, str] | None:
    """The site's connection and sample time, if both are known and current.

    Tesla can report grid_status Active while the site is islanded. The
    island status describes the site's connection; it has no syncing state.
    """
    island = live.get("island_status")
    status = GRID_ISLAND_STATES.get(island) if isinstance(island, str) else None
    if status is None:
        return None
    stamp = _live_timestamp(live)
    if stamp is None or stamp - read_at > timedelta(seconds=60):
        return None
    # Allow small clock differences. Cap at the original read, even on later polls.
    stamp = min(stamp, read_at)
    if not timedelta(0) <= now - stamp <= max_age:
        return None
    return status, stamp.isoformat()


def live_readings(live: dict[str, Any]) -> dict[str, float]:
    """The readings in LIVE_READINGS that the live status has a number for.
    Home power never below 0 W, as from the gateway."""
    readings = {key: round(float(live[source]), 1) for key, source in LIVE_READINGS.items()
                if _number((live or {}).get(source))}
    if "home_power" in readings:
        readings["home_power"] = max(0.0, readings["home_power"])
    for key, source in LIVE_ENERGY.items():
        value = (live or {}).get(source)
        if _number(value) and (value > 0 or (value == 0 and key == "battery_remaining_kwh")):
            readings[key] = round(float(value) / 1000, 2)
    full, remaining = readings.get("battery_full_kwh"), readings.get("battery_remaining_kwh")
    if full and remaining is not None:
        # Above the app's 0 %, as from the gateway.
        readings["battery_usable_kwh"] = round(max(0.0, remaining - full * APP_HIDDEN_PCT / 100), 2)
    # The rest the live status has: grid services and generator power (W),
    # whether the site can back up the house, and how long the usable energy
    # lasts at the current load (the gateway's own estimate, locally).
    for key in ("grid_services_power", "generator_power"):
        if _number((live or {}).get(key)):
            readings[key] = round(float(live[key]), 1)
    if isinstance((live or {}).get("backup_capable"), bool):
        readings["backup_capable"] = live["backup_capable"]
    usable, home = readings.get("battery_usable_kwh"), readings.get("home_power")
    if usable is not None and home and home > 0:
        readings["backup_hours"] = round(usable * 1000 / home, 2)
    return readings


def island_status(live: dict[str, Any]) -> str | None:
    """Tesla's own word for the site's connection (on_grid,
    off_grid_intentional, off_grid_unintentional), when the live status has it."""
    island = (live or {}).get("island_status")
    return island if isinstance(island, str) and island in GRID_ISLAND_STATES else None


# How long a call from a worker thread waits for the Owner API: longer than
# the requests' own timeouts, with one token refresh and one retry.
RUN_TIMEOUT = 60


class OwnerBackup:
    """Settings client over the Owner API (aiopytedapi's site client), with
    the token cache pypowerwall's cloud mode used. Called from executor
    threads; the requests run on the event loop."""

    mode = "cloud"

    def __init__(self, hass: HomeAssistant, authpath: str, email: str, site_id: int | None = None) -> None:
        self._hass = hass
        self._authpath = authpath
        self._email = email
        self._site_id = site_id
        self._http: Any = None
        self._site: Any = None
        self._renew_after = 0.0

    def _run[T](self, coro: Awaitable[T]) -> T:
        try:
            result: T = wait_for(self._hass, coro, RUN_TIMEOUT)
            return result
        except TimeoutError as err:
            raise tesla.CloudConnectionError("the Owner API did not answer in time") from err

    def connect(self) -> OwnerBackup:
        """Sign in with the saved token and find the site. Raises when there
        is no token, or Tesla refuses it or doesn't list the site."""
        path = os.path.join(self._authpath, AUTH_FILE)
        email, token, url = tesla.load_token(path, self._email)

        async def save(new: Any) -> None:
            try:
                await tesla.save_token_async(path, email, new, url=url)
            except OSError as err:
                _LOGGER.warning("The renewed Owner API token could not be saved (%s): the sign-in is lost "
                                "at the next restart", type(err).__name__)

        self._http = self._run(tesla.open_client())
        api = tesla.OwnerApi(self._http, token, sso_base_url=url, on_token_update=save)
        # This entry's site; the shared .pypowerwall.site file is only a
        # fallback for entries made before 2.2.
        site_id = self._site_id or tesla.read_site_file(os.path.join(self._authpath, SITE_FILE))
        self._site = tesla.EnergySiteClient(api, site_id=site_id)
        try:
            self._run(self._site.connect())
        except Exception:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Close the connection to Tesla (from any thread, without waiting)."""
        http, self._http = self._http, None
        if http is not None:
            self._hass.loop.call_soon_threadsafe(lambda: self._hass.async_create_task(http.aclose()))

    def renew_token(self) -> bool:
        """Refresh the access token when it expires within OWNER_RENEW_SECONDS,
        so no call gets HTTP 401 for it first. True if it was refreshed; a
        failure is only logged, as a call that gets HTTP 401 still refreshes."""
        if time.monotonic() < self._renew_after:
            return False
        try:
            renewed = bool(self._run(self._site.api.refresh_if_expiring(OWNER_RENEW_SECONDS)))
        except Exception as err:  # noqa: BLE001
            self._renew_after = time.monotonic() + OWNER_RENEW_RETRY_SECONDS
            _LOGGER.debug("Owner API token renewal failed: %s", err)
            return False
        if renewed:
            _LOGGER.debug("Renewed the Owner API token")
        return renewed

    def _site_info(self, fresh: bool = False) -> dict[str, Any]:
        return self._run(self._site.get_site_info(force=fresh))

    # -- reads (the local client's names) --------------------------------

    def get_mode(self) -> str | None:
        return self._site_info().get("default_real_mode")

    def get_reserve(self) -> float | None:
        value = self._site_info().get("backup_reserve_percent")
        return float(value) if _number(value) else None

    def get_grid_charging(self) -> bool | None:
        info = self._site_info()
        if not info:
            return None
        return not (info.get("components") or {}).get("disallow_charge_from_grid_with_solar_installed", False)

    def get_grid_export(self) -> str | None:
        components = self._site_info().get("components") or {}
        if not components:
            return None
        # non_export_configured is not used (aiopytedapi's own read reports
        # "never" for it): it stays true on sites that do
        # export with "battery_ok"; the gateway and Tesla Fleet report the
        # rule itself.
        return components.get("customer_preferred_export_rule") or "battery_ok"

    def get_extras(self) -> dict[str, Any]:
        """Storm Watch and other cloud-only values."""
        info = self._site_info()
        if not info:
            return {}
        return site_extras(info, info.get("user_settings") or {}, info.get("components") or {}, self.get_live())

    def get_live(self) -> dict[str, Any]:
        """The site's live status (power, battery level, Wall Connectors)."""
        return self._run(self._site.get_live_status())

    def get_tariff(self) -> dict[str, Any] | None:
        """The site's tariff from the Owner API (Tesla's SITE_TARIFF), read fresh."""
        tariff = self._run(self._site.get_tariff(force=True))
        return tariff if isinstance(tariff, dict) and tariff else None

    def get_energy_history(self, period: str, day: date | None = None) -> tesla.SiteHistory:
        """Tesla's energy history for one period (read fresh: the coordinator
        keeps its own cache); with `day`, the day history of that day."""
        if day is None:
            history: tesla.SiteHistory = self._run(self._site.get_history("energy", period, force=True))
            return history
        start, end = day_bounds(day, self._site_info().get("installation_time_zone"))
        history = self._run(self._site.get_history("energy", period, start=start, end=end, force=True))
        return history

    def get_self_powered(self, day: date | None = None) -> dict[str, Any] | None:
        """The Tesla app's Self-Powered shares of `day`, today in the site's
        time zone without one (self_powered); None when Tesla has none."""
        zone = self._site_info().get("installation_time_zone")
        start, end = day_bounds(day or site_today(zone), zone)
        history = self._run(self._site.get_history("self_consumption", "day", start=start, end=end, force=True))
        return self_powered(history.raw)

    def get_energy_value(self, day: date | None = None) -> dict[str, Any] | None:
        """The Tesla app's Energy Value of `day`, today in the site's time
        zone without one (energy_value); None when Tesla has none. The
        library has no call for this history kind: the Owner API's own request."""
        zone = self._site_info().get("installation_time_zone")
        start, end = day_bounds(day or site_today(zone), zone)
        params = {"kind": "savings", "period": "day", "time_zone": str(start.tzinfo),
                  "start_date": start.isoformat(), "end_date": end.isoformat()}
        path = f"api/1/energy_sites/{self._site.site_id}/calendar_history"
        return energy_value(self._run(self._site.api.request("GET", path, params=params)))

    def get_charging(self) -> dict[str, Any] | None:
        """What the Wall Connectors charged today in the site's time zone
        (charging_day), read fresh."""
        zone = self._site_info().get("installation_time_zone")
        day = site_today(zone)
        start, end = day_bounds(day, zone)
        history = self._run(self._site.get_charge_sessions(start, end, force=True))
        return charging_day(history.series, day, zone)

    def get_backup_time(self) -> float | None:
        """Tesla's own backup time estimate, in hours (the library has no
        call for it: its request, the site's own endpoint)."""
        path = f"api/1/energy_sites/{self._site.site_id}/backup_time_remaining"
        answer = self._run(self._site.api.request("GET", path))
        return backup_hours(answer.get("response") if isinstance(answer, dict) else None)

    def get_backup_history(self) -> dict[str, Any]:
        """Tesla's backup history of the last month: the times the site ran
        off-grid (read fresh: the coordinator keeps its own cache)."""
        return dict(self._run(self._site.get_history("backup", "month", force=True)).raw)

    def get_programs(self) -> Any:
        """The site's VPP programs as the Tesla app reads them (an Owner API
        endpoint Tesla doesn't document), for diagnostics (#62)."""
        path = f"api/1/energy_sites/{self._site.site_id}/programs"
        answer = self._run(self._site.api.request("GET", path))
        return answer.get("response") if isinstance(answer, dict) else answer

    def relay_api(self) -> tuple[Any, int]:
        """The Owner API client and the site, for the cloud relay."""
        return self._site.api, int(self._site.site_id)

    # -- writes ----------------------------------------------------------

    def _command(self, coro: Any) -> dict[str, Any]:
        """A settings write, which raises unless Tesla accepts it."""
        result = self._run(coro)
        return result if isinstance(result, dict) and result else {"ok": True}

    def set_mode(self, mode: str) -> dict[str, Any]:
        return self._command(self._site.set_mode(mode))

    def set_reserve(self, level: int) -> dict[str, Any]:
        return self._command(self._site.set_reserve(int(level)))

    def set_grid_charging(self, enabled: bool) -> dict[str, Any]:
        return self._command(self._site.set_grid_charging(bool(enabled)))

    def set_grid_export(self, mode: str) -> dict[str, Any]:
        return self._command(self._site.set_grid_export(mode))

    def set_storm_watch(self, enabled: bool) -> dict[str, Any]:
        return self._command(self._site.set_storm_watch(bool(enabled)))

    def set_off_grid_reserve(self, percent: int) -> dict[str, Any]:
        return self._command(self._site.set_off_grid_reserve(int(percent)))

    def set_tariff(self, tou_settings: dict[str, Any]) -> dict[str, Any]:
        """Write time-of-use settings ({"tariff_content_v2": ...})."""
        return self._command(self._site.set_tariff(tou_settings))
