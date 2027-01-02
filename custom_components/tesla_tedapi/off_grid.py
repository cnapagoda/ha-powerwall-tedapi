"""Go off-grid and reconnect.

Tesla's setIslandMode command (signed v1r) opens or closes the grid contactor,
like "Go off-grid" in the Tesla app. Each command is checked against the
gateway's grid status. An off-grid run started here reconnects at its end time,
or when the battery falls to its floor, which the Powerwall itself doesn't do.
The run is saved, so these checks go on after a restart.

A cloud-only entry that reads the gateway through Tesla's cloud can send the
same commands through it (2.12.0, option): the checks then run on a reading
up to one poll (5 minutes) old, and a reconnect needs Tesla's cloud. Not for
curtailment.

A gateway may accept the command and stay on the grid. With black_start
(2.13.0, off unless asked for) Tesla's black start request is then sent too,
which asks the gateway to start the transition now, and the wait starts
again. Not tested on hardware; over the signed connection to the gateway
itself only.

A run for curtailment (2.9.0: solar on the Powerwall's own inputs is throttled
to what the house and battery take while off-grid) has a higher battery floor,
a daily limit and ends at midnight; reconnect_grid with curtailment_only ends
only such a run, so an automation never ends one it didn't start."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONTACTOR_CLOUD_POLL_SECONDS,
    CONTACTOR_POLL_SECONDS,
    CONTACTOR_WAIT_SECONDS,
    DOMAIN,
    EVENT_OFF_GRID_ENDED,
    OFF_GRID_CURTAIL_DAILY_MINUTES,
    OFF_GRID_CURTAIL_MIN_SOC,
    RECONNECT_RETRY_SECONDS,
)
from .coordinator import TedapiCoordinator
from .privacy import scrub

_LOGGER = logging.getLogger(__name__)


def _midnight(now: datetime) -> datetime:
    """The next local midnight."""
    return dt_util.start_of_local_day(dt_util.as_local(now).date() + timedelta(days=1))


def off_grid_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.off_grid")


class OffGridUnloaded(HomeAssistantError):
    """The entry unloaded during a wait for the grid contactor."""

    def __init__(self) -> None:
        super().__init__(translation_domain=DOMAIN, translation_key="off_grid_wait_unloaded")


@dataclass
class OffGridState:
    started: datetime
    ends: datetime | None
    min_soc: float | None
    curtailment: bool = False


class OffGridSession:
    """At most one off-grid run per Powerwall."""

    def __init__(self, hass: HomeAssistant, coordinator: TedapiCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.state: OffGridState | None = None
        self.last_end_reason: str | None = None
        self._store = off_grid_store(hass, coordinator.config_entry.entry_id)
        self._unsubs: list[CALLBACK_TYPE] = []
        self._busy = False
        # Set from the go off-grid command until the run is saved, so a poll in
        # between doesn't count the switch as a grid outage.
        self.starting = False
        self._go_lock = asyncio.Lock()
        self._retry_at: float | None = None
        self._issue = False
        # Off-grid time for curtailment already used today: (local date, s).
        self._curtailed: tuple[str, float] | None = None
        # Set when the entry unloads: a wait for the contactor ends at once.
        self._unloaded = asyncio.Event()

    @property
    def intentional(self) -> bool:
        """An off-grid run started here is on (or being started)."""
        return self.starting or self.state is not None

    @property
    def _issue_id(self) -> str:
        return f"off_grid_reconnect_failed_{self.coordinator.config_entry.entry_id}"

    def as_dict(self) -> dict[str, Any]:
        s = self.state
        if s is None:
            return {"off_grid_run": False, "last_end_reason": self.last_end_reason}
        return {
            "off_grid_run": True,
            "off_grid_since": s.started.isoformat(),
            "reconnect_at": s.ends.isoformat() if s.ends else None,
            "reconnect_below": s.min_soc,
            "curtailment": s.curtailment,
        }

    def curtailed_seconds(self, now: datetime) -> float:
        """Seconds off-grid for curtailment today (local time), a running run
        included."""
        today = dt_util.as_local(now).date().isoformat()
        used = self._curtailed[1] if self._curtailed and self._curtailed[0] == today else 0.0
        s = self.state
        if s is not None and s.curtailment:
            since = max(s.started, dt_util.start_of_local_day(dt_util.as_local(now).date()))
            used += max(0.0, (now - since).total_seconds())
        return used

    def _soc(self) -> float | None:
        data = self.coordinator.data or {}
        if not data.get("local_ok", True):
            return None
        return data.get("battery_level")

    # ---- control ----

    async def async_go_off_grid(self, minutes: int | None, min_soc: float | None, *,
                                curtailment: bool = False, daily_limit: int | None = None,
                                black_start: bool = False) -> dict[str, Any]:
        # One at a time: a second call waits for the first, then replaces its
        # run. Two at once would leave the first one's timers behind.
        async with self._go_lock:
            return await self._async_go_off_grid(minutes, min_soc, curtailment=curtailment,
                                                 daily_limit=daily_limit, black_start=black_start)

    async def _async_go_off_grid(self, minutes: int | None, min_soc: float | None, *,
                                 curtailment: bool, daily_limit: int | None,
                                 black_start: bool) -> dict[str, Any]:
        if black_start and self.coordinator.cloud_only:
            raise ServiceValidationError(
                "A black start needs the signed (v1r) connection to the Powerwall itself",
                translation_domain=DOMAIN, translation_key="black_start_needs_local",
            )
        if curtailment and self.coordinator.cloud_only:
            # Off and on again by an automation, each reconnect depending on
            # Tesla's cloud: only over the signed connection.
            raise ServiceValidationError(
                "Going off-grid for curtailment needs the signed (v1r) connection",
                translation_domain=DOMAIN, translation_key="off_grid_curtailment_needs_v1r",
            )
        data = self.coordinator.data or {}
        status = data.get("grid_status") if data.get("local_ok") else None
        if status != "UP":
            raise ServiceValidationError(
                "The Powerwall is not connected to the grid",
                translation_domain=DOMAIN, translation_key="off_grid_not_on_grid",
                translation_placeholders={"status": str(status)},
            )
        if min_soc is None:
            # Never run the house below the backup reserve unless asked to.
            reserve = data.get("reserve")
            if isinstance(reserve, (int, float)):
                min_soc = float(reserve)
            if curtailment:
                min_soc = max(min_soc or 0.0, float(OFF_GRID_CURTAIL_MIN_SOC))
        soc = self._soc()
        if min_soc is not None and isinstance(soc, (int, float)) and soc <= min_soc:
            raise ServiceValidationError(
                f"Battery level {soc}% is at or below {min_soc}%",
                translation_domain=DOMAIN, translation_key="off_grid_battery_low",
                translation_placeholders={"soc": str(soc), "limit": str(min_soc)},
            )
        left = None
        if curtailment:
            now = dt_util.utcnow()
            limit = (daily_limit or OFF_GRID_CURTAIL_DAILY_MINUTES) * 60
            left = min(limit - self.curtailed_seconds(now), (_midnight(now) - now).total_seconds())
            if left < 60:
                raise ServiceValidationError(
                    "The daily off-grid time for curtailment is used up",
                    translation_domain=DOMAIN, translation_key="off_grid_daily_limit",
                    translation_placeholders={"minutes": str(limit // 60)},
                )

        self.starting = True
        black_started = False
        try:
            result = await self.coordinator.async_send_island(True)
            status = await self._async_wait(lambda s: s != "UP")
            if status is None and black_start:
                black_started = await self._async_black_start()
                if black_started:
                    status = await self._async_wait(lambda s: s != "UP")
        except OffGridUnloaded:
            # The command was accepted, so the Powerwall may go off-grid: the
            # run is saved, and watched when the entry loads again.
            await self._async_save_run(minutes, min_soc, curtailment, left)
            _LOGGER.warning("Unloaded while waiting for the Powerwall to go off-grid: the run is saved "
                            "and watched when the integration loads again")
            raise
        finally:
            self.starting = False
        if status is None:
            # Take the request back, so the contactor doesn't open later on.
            try:
                await self.coordinator.async_send_island(False)
            except HomeAssistantError as err:
                _LOGGER.warning("Could not take back the off-grid request: %s", scrub(err))
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="off_grid_black_start_failed" if black_start else "off_grid_not_confirmed")

        self._cancel_timers()
        self._retry_at = None
        await self._async_save_run(minutes, min_soc, curtailment, left)
        self._arm()
        _LOGGER.warning("The Powerwall is off-grid (%s%s); it reconnects %s", status,
                        ", for curtailment" if curtailment else "", self._plan())
        self.coordinator.async_update_listeners()
        self.hass.async_create_task(self.coordinator.async_request_refresh())
        return {**self.as_dict(), "grid_status": status, "response": result,
                **({"black_start": True} if black_started else {})}

    async def _async_black_start(self) -> bool:
        """The gateway accepted go off-grid and stayed on the grid: ask it
        to start the transition now. False when it didn't take the request."""
        _LOGGER.warning("The Powerwall accepted go off-grid and stayed on the grid: requesting a black start")
        try:
            await self.coordinator.async_send_black_start()
        except HomeAssistantError as err:
            _LOGGER.warning("The black start request failed: %s", scrub(err))
            return False
        return True

    async def async_reconnect(self, reason: str = "requested", *, curtailment_only: bool = False) -> dict[str, Any]:
        """Close the contactor (also when no run is known, e.g. one started in
        the Tesla app) and wait until the Powerwall syncs back to the grid.
        With curtailment_only, only a run started here for curtailment."""
        if curtailment_only and not (self.state is not None and self.state.curtailment):
            return {"reconnected": False}
        if self._unloaded.is_set():
            raise OffGridUnloaded
        result = await self.coordinator.async_send_island(False)
        status = await self._async_wait(lambda s: s in ("UP", "SYNCING"))
        if status is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="reconnect_not_confirmed")
        await self._async_end(reason)
        self.hass.async_create_task(self.coordinator.async_request_refresh())
        return {"grid_status": status, "response": result}

    async def async_load(self) -> None:
        """Pick up a run saved before a restart or reload."""
        stored = await self._store.async_load()
        if not stored:
            return
        used = stored.get("curtailed")
        if (isinstance(used, dict) and isinstance(used.get("date"), str)
                and isinstance(used.get("seconds"), (int, float))):
            self._curtailed = (used["date"], float(used["seconds"]))
        started = dt_util.parse_datetime(stored.get("started") or "")
        if started is None:
            if self._curtailed is None:
                await self._store.async_remove()
            return
        ends = dt_util.parse_datetime(stored["ends"]) if stored.get("ends") else None
        self.state = OffGridState(started, ends, stored.get("min_soc"), stored.get("curtailment") is True)
        data = self.coordinator.data or {}
        if data.get("local_ok") and data.get("grid_status") == "UP":
            if (dt_util.utcnow() - started).total_seconds() > CONTACTOR_WAIT_SECONDS:
                await self._async_end("reconnected_elsewhere")
                return
            # Saved moments ago (an unload right after the command): the
            # contactor may still open, see _check.
        else:
            _LOGGER.warning("An off-grid run started %s is still on; it reconnects %s", started, self._plan())
        self._arm()

    def async_shutdown(self) -> None:
        """Entry unloading: stop watching, and end a wait for the contactor.
        A run stays saved and is watched again when the entry loads; the
        Powerwall stays off-grid meanwhile."""
        self._unloaded.set()
        self._cancel_timers()
        if self.state is not None:
            _LOGGER.warning("Unloading while the Powerwall is off-grid: it stays off-grid until "
                            "the integration loads again or it is reconnected")

    # ---- internals ----

    def _plan(self) -> str:
        s = self.state
        parts = []
        if s and s.ends:
            parts.append(f"at {dt_util.as_local(s.ends).isoformat(timespec='minutes')}")
        if s and s.min_soc is not None:
            parts.append(f"when the battery falls to {s.min_soc}%")
        return " or ".join(parts) or "only when asked to"

    def _state_to_save(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if (s := self.state) is not None:
            out = {"started": s.started.isoformat(), "ends": s.ends.isoformat() if s.ends else None,
                   "min_soc": s.min_soc, "curtailment": s.curtailment}
        if self._curtailed is not None:
            out["curtailed"] = {"date": self._curtailed[0], "seconds": round(self._curtailed[1])}
        return out

    async def _async_save_run(self, minutes: int | None, min_soc: float | None, curtailment: bool,
                              left: float | None) -> None:
        """A run that starts now, with at most `left` seconds (curtailment)."""
        now = dt_util.utcnow()
        ends = now + timedelta(minutes=minutes) if minutes else None
        if left is not None:
            ends = min(ends or now + timedelta(seconds=left), now + timedelta(seconds=left))
        self.state = OffGridState(now, ends, min_soc, curtailment)
        await self._store.async_save(self._state_to_save())

    async def _async_wait(self, done: Callable[[str], bool]) -> str | None:
        """The gateway's grid status once done() accepts it, or None after
        CONTACTOR_WAIT_SECONDS. Not past an unload (OffGridUnloaded): the
        connection is closed then, and every read would fail."""
        deadline = time.monotonic() + CONTACTOR_WAIT_SECONDS
        poll = CONTACTOR_CLOUD_POLL_SECONDS if self.coordinator.cloud_only else CONTACTOR_POLL_SECONDS
        while not self._unloaded.is_set():
            status = await self.coordinator.async_read_grid_status()
            if status is not None and done(status):
                return status
            if self._unloaded.is_set():
                break
            if time.monotonic() >= deadline:
                return None
            with suppress(TimeoutError):
                await asyncio.wait_for(self._unloaded.wait(), poll)
        raise OffGridUnloaded

    def _arm(self) -> None:
        self._unsubs = [self.coordinator.async_add_listener(self._check)]
        if self.state and self.state.ends:
            self._unsubs.append(async_track_point_in_utc_time(self.hass, self._at_end, self.state.ends))

    def _cancel_timers(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    @callback
    def _at_end(self, _now: datetime) -> None:
        self._check()

    @callback
    def _check(self) -> None:
        """After each poll and at the end time: reconnect when the run is over or
        the battery is low; forget the run if the grid came back elsewhere."""
        state = self.state
        if state is None or self._busy:
            return
        now = dt_util.utcnow()
        data = self.coordinator.data or {}
        if (data.get("local_ok") and data.get("grid_status") == "UP"
                and (now - state.started).total_seconds() > CONTACTOR_WAIT_SECONDS):
            self.hass.async_create_task(self._async_end("reconnected_elsewhere"))
            return
        soc = self._soc()
        reason = None
        if state.ends and now >= state.ends:
            reason = "completed"
        elif state.min_soc is not None and isinstance(soc, (int, float)) and soc <= state.min_soc:
            reason = "min_soc"
        if reason and (self._retry_at is None or time.monotonic() >= self._retry_at):
            self._busy = True
            self.hass.async_create_task(self._async_auto_reconnect(reason))

    async def _async_auto_reconnect(self, reason: str) -> None:
        try:
            _LOGGER.warning("Reconnecting the Powerwall to the grid (%s)", reason)
            await self.async_reconnect(reason)
        except OffGridUnloaded:
            # Not a failure: the saved run is checked when the entry loads.
            _LOGGER.info("Unloaded during the grid reconnect (%s): the off-grid run is checked when "
                         "the integration loads again", reason)
        except HomeAssistantError as err:
            self._retry_at = time.monotonic() + RECONNECT_RETRY_SECONDS
            _LOGGER.error("Automatic grid reconnect (%s) failed, trying again in %s s: %s",
                          reason, RECONNECT_RETRY_SECONDS, scrub(err))
            if self.coordinator.cloud_only:
                # Polls through Tesla's cloud are minutes apart: the next
                # try doesn't wait for one.
                self._unsubs.append(async_call_later(self.hass, RECONNECT_RETRY_SECONDS + 1, self._at_end))
            if not self._issue:
                self._issue = True
                ir.async_create_issue(
                    self.hass, DOMAIN, self._issue_id,
                    is_fixable=False,
                    is_persistent=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="off_grid_reconnect_failed",
                    translation_placeholders={"soc": str(self._soc())},
                )
        finally:
            self._busy = False

    async def _async_end(self, reason: str) -> None:
        self._cancel_timers()
        self._retry_at = None
        if self._issue:
            self._issue = False
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        state = self.state
        if state is None:
            return
        if state.curtailment:
            now = dt_util.utcnow()
            self._curtailed = (dt_util.as_local(now).date().isoformat(), self.curtailed_seconds(now))
        self.state = None
        if self._curtailed is not None:
            await self._store.async_save(self._state_to_save())
        else:
            await self._store.async_remove()
        self.last_end_reason = reason
        _LOGGER.warning("Off-grid run ended (%s)", reason)
        self.hass.bus.async_fire(EVENT_OFF_GRID_ENDED, {
            "config_entry_id": self.coordinator.config_entry.entry_id,
            "reason": reason,
            "battery_level": self._soc(),
            "curtailment": state.curtailment,
        })
        self.coordinator.async_update_listeners()
