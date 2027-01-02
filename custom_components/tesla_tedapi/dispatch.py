"""Managed battery dispatch sessions.

A dispatch tells the Powerwall to run the battery at a fixed power, overriding
its backup reserve and export setting. Instead of sending the full duration at
once, a session sends short commands (DISPATCH_CHUNK_SECONDS) and renews them,
so the Powerwall goes back to normal within minutes if Home Assistant stops. It
also stops on state-of-charge limits, which the Powerwall itself ignores, and
is only renewed while the battery level it checks them against is fresh.
With the option on, a charge turns Grid charging on for its duration.

A freeze runs the battery one way only, at the power the readings call for:
charge_only charges from the solar the home doesn't use, discharge_only covers
what the home uses beyond solar. Without a fresh reading it holds (0 W).

Firmware that refuses battery commands from the key (#52) can still charge to
a level or hold the battery: with the option on, charge_to and the charge-only
freeze set the backup reserve instead and put it back at the end (a fallback
session; nothing is sent or renewed, the Powerwall does the work)."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import logging
import math
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DISPATCH_FALLBACK,
    CONF_DISPATCH_FLOOR_RESERVE,
    CONF_DISPATCH_GRID_CHARGING,
    CONF_DISPATCH_MAX_WATTS,
    CONF_DISPATCH_STALE_MINUTES,
    DISPATCH_CHUNK_SECONDS,
    DISPATCH_CLOUD_CHUNK_SECONDS,
    DISPATCH_CLOUD_RENEW_SECONDS,
    DISPATCH_DEFAULT_WATTS,
    DISPATCH_FALLBACK_SETTLE_SECONDS,
    DISPATCH_FALLBACK_STALE_SECONDS,
    DISPATCH_FRESH_READ_SECONDS,
    DISPATCH_GRID_RETRY_SECONDS,
    DISPATCH_MAX_FAILURES,
    DISPATCH_RENEW_SECONDS,
    DISPATCH_STALE_MINUTES_MAX,
    DISPATCH_STALE_MINUTES_MIN,
    DISPATCH_STALE_POLLS,
    DISPATCH_STALE_SECONDS,
    DOMAIN,
    EVENT_DISPATCH_ENDED,
    FREEZE_STEP_WATTS,
)
from .coordinator import NOT_GRANTED_KEY, REMOTE_SERVICE_KEY, TedapiCoordinator
from .privacy import scrub

_LOGGER = logging.getLogger(__name__)
# aiopytedapi logs a warning for every accepted dispatch command.
LIBRARY_DISPATCH_LOGGER = "aiopytedapi.client"
# The refusals a charge may answer through the backup reserve instead (option):
# the firmware's, and Tesla's cloud not carrying the command either.
FALLBACK_KEYS = frozenset({NOT_GRANTED_KEY, REMOTE_SERVICE_KEY, "dispatch_cloud_failed",
                           "dispatch_cloud_no_backup"})


class RepeatDispatchFilter(logging.Filter):
    """Drops the library's per-command warning. A session renews its command
    every 30 seconds, and its start is logged here with the same warning."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not str(record.msg).startswith("Battery dispatch accepted")


def quiet_dispatch_repeats() -> None:
    logger = logging.getLogger(LIBRARY_DISPATCH_LOGGER)
    if not any(isinstance(f, RepeatDispatchFilter) for f in logger.filters):
        logger.addFilter(RepeatDispatchFilter())


def _direction(power_watts: float) -> int:
    """1 discharge, -1 charge, 0 hold."""
    return (power_watts > 0) - (power_watts < 0)


@dataclass
class DispatchState:
    power_watts: float
    started: datetime
    ends: datetime
    min_soc: float | None
    max_soc: float | None
    # Started by charge_to / discharge_to: reaching the limit is the goal.
    target: bool = False
    # A freeze (charge_only / discharge_only): power_watts is the power last
    # sent, which follows the readings up to cap.
    freeze: str | None = None
    cap: float = 0.0
    # "reserve": the firmware refused the command, so this session runs
    # through the backup reserve (option); fallback_at is when it was written,
    # fallback_cloud whether through Tesla's cloud, and fallback_stale the
    # reserve values from before it (a late reading still shows one).
    fallback: str | None = None
    fallback_at: float = 0.0
    fallback_cloud: bool = False
    fallback_stale: frozenset[int] = frozenset()


class DispatchSession:
    """At most one active dispatch per Powerwall."""

    def __init__(self, hass: HomeAssistant, coordinator: TedapiCoordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.state: DispatchState | None = None
        self.last_end_reason: str | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        # When the last command was sent and how long it covers: through
        # Tesla's cloud a session renews less often than it ticks.
        self._sent_at: float | None = None
        self._sent_chunk: int = DISPATCH_CHUNK_SECONDS
        self._failures = 0
        # Whether a missing battery level has been logged for this stretch.
        self._stale_logged = False
        self._listeners: list[Callable[[], None]] = []
        # Every command to the gateway (start, renewal, resume) is sent under
        # this lock, so they reach it in order: a resume can't overtake a
        # renewal still on its way and be undone by it. A stop cancels both
        # queued and in-flight starts. A timer only ends its own session.
        self._send_lock = asyncio.Lock()
        self._stops = 0
        self._starting = False  # an initial send can outlive an unload
        # Turning Grid charging back off after a charge (option): one at a
        # time, retried at most every DISPATCH_GRID_RETRY_SECONDS.
        self._grid_lock = asyncio.Lock()
        self._grid_retry_at = 0.0
        self._pending_charges: set[object] = set()
        self._grid_release_deferred = False
        # Putting the backup reserve back after a fallback session: likewise.
        self._reserve_lock = asyncio.Lock()
        self._reserve_retry_at = 0.0
        # A fallback session is writing the reserve (its state isn't installed
        # yet): the readings that write causes mustn't put the reserve back.
        self._fallback_starting = False
        # A freeze's new power after a reading is being sent.
        self._freeze_pending = False

    @callback
    def async_setup(self) -> CALLBACK_TYPE:
        """Listen to every reading: Grid charging a charge turned on is turned
        off again also when that failed at the end, or the session ended with
        a restart."""
        return self.coordinator.async_add_listener(self._on_any_reading)

    # ---- listeners (entities) ----

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(update)

        @callback
        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # ---- helpers ----

    @property
    def active(self) -> bool:
        return self.state is not None

    def _soc(self) -> float | None:
        data = self.coordinator.data or {}
        if not data.get("local_ok", True):
            return None
        return data.get("battery_level")

    def _limit_hit(self, state: DispatchState) -> str | None:
        """The limit a charge or discharge has reached. A freeze doesn't end
        at its limit: it holds there (_freeze_power), unless it's
        discharge_to following the home's use, which ends at its target."""
        soc = self._soc()
        if soc is None:
            return None
        if state.freeze is not None:
            if state.target and state.min_soc is not None and soc <= state.min_soc:
                return "min_soc"
            return None
        if state.power_watts > 0 and state.min_soc is not None and soc <= state.min_soc:
            return "min_soc"
        if state.power_watts < 0 and state.max_soc is not None and soc >= state.max_soc:
            return "max_soc"
        return None

    def _chunk_seconds(self) -> int:
        """How long one command covers: longer through Tesla's cloud, where
        each renewal is a cloud request."""
        return DISPATCH_CLOUD_CHUNK_SECONDS if self.coordinator.commands_via_cloud else DISPATCH_CHUNK_SECONDS

    def _chunk(self, state: DispatchState) -> int:
        left = (state.ends - dt_util.utcnow()).total_seconds()
        return max(1, min(self._chunk_seconds(), math.ceil(left)))

    def _mark_sent(self, chunk: int) -> None:
        self._sent_at, self._sent_chunk = time.monotonic(), chunk

    def _renewal_due(self) -> bool:
        """Locally a command is renewed at every tick. Through Tesla's cloud
        only every DISPATCH_CLOUD_RENEW_SECONDS, or half the command's length
        if that's shorter, so a failed renewal still has ticks to retry."""
        if not self.coordinator.commands_via_cloud or self._sent_at is None:
            return True
        return time.monotonic() - self._sent_at >= min(DISPATCH_CLOUD_RENEW_SECONDS, self._sent_chunk / 2)

    def as_dict(self) -> dict[str, Any]:
        s = self.state
        if s is None:
            return {"active": False, "last_end_reason": self.last_end_reason}
        return {
            "active": True,
            "power_watts": s.power_watts,
            "started": s.started.isoformat(),
            "ends": s.ends.isoformat(),
            "min_soc": s.min_soc,
            "max_soc": s.max_soc,
            "target_soc": (s.max_soc if s.power_watts < 0 else s.min_soc) if s.target else None,
            "freeze": s.freeze,
            "max_power_watts": s.cap if s.freeze else None,
            # "reserve" while the firmware refuses battery commands and the
            # session runs through the backup reserve instead (option).
            "fallback": s.fallback,
            # The commands go through Tesla's cloud while the firmware refuses
            # them locally (option).
            "via_cloud": self.coordinator.commands_via_cloud,
        }

    # ---- control ----

    async def async_start(self, power_watts: float, duration_seconds: int,
                          min_soc: float | None, max_soc: float | None,
                          *, target: bool = False, freeze: str | None = None,
                          max_power: float | None = None) -> dict[str, Any]:
        """A dispatch at power_watts, or with `freeze` one that follows the
        readings in that direction, up to max_power (power_watts is ignored)."""
        if not self.coordinator.dispatch_supported:
            raise ServiceValidationError(
                "Battery dispatch needs the signed (v1r) connection",
                translation_domain=DOMAIN, translation_key="dispatch_needs_v1r",
            )
        options = self.coordinator.config_entry.options
        # The user's own limit (Largest dispatch power); within it the gateway decides.
        cap = options.get(CONF_DISPATCH_MAX_WATTS, DISPATCH_DEFAULT_WATTS)
        asked = (max_power if max_power is not None else cap) if freeze else power_watts
        if abs(asked) > cap:
            raise ServiceValidationError(
                f"{asked} W is above the {cap} W limit set in the integration options",
                translation_domain=DOMAIN, translation_key="dispatch_power_cap",
                translation_placeholders={"power": str(asked), "cap": str(cap)},
            )
        discharges = power_watts > 0 if freeze is None else freeze == "discharge_only"
        if discharges and min_soc is None and options.get(CONF_DISPATCH_FLOOR_RESERVE, True):
            # Without a floor a discharge would run the battery below the backup
            # reserve; stop there unless the caller gives min_soc.
            reserve = (self.coordinator.data or {}).get("reserve")
            if isinstance(reserve, (int, float)):
                min_soc = float(reserve)
        now = dt_util.utcnow()
        state = DispatchState(power_watts, now, now + timedelta(seconds=duration_seconds),
                              min_soc, max_soc, target, freeze, float(abs(asked)))
        if power_watts >= 0 or freeze is not None:
            return await self._async_start(state)
        # A charge can be waiting for a fresh reading or a previous command
        # when the old charge ends. Keep Grid charging until its outcome is known.
        pending = object()
        self._pending_charges.add(pending)
        try:
            return await self._async_start(state)
        finally:
            self._pending_charges.discard(pending)
            if not self._pending_charges and self._grid_release_deferred:
                await self._async_release_grid_charging()

    async def _async_start(self, state: DispatchState) -> dict[str, Any]:
        """Check the latest reading, send the first command and install the session."""
        stops = self._stops
        power_watts, freeze = state.power_watts, state.freeze
        # A charge or discharge needs a fresh battery level to check its
        # limits against. Refusing here also covers a planner re-sending its
        # dispatch every few minutes: a re-send can't keep a blind session
        # going (a 0 W hold moves no energy, so it may). A freeze holds
        # until a fresh reading arrives instead.
        age = self._level_age()
        stale = age is None or age > self._stale_limit()
        if freeze is not None:
            if stale:
                await self._async_fresh_level(DISPATCH_FRESH_READ_SECONDS)
        elif (power_watts != 0 and stale
                and not await self._async_fresh_level(DISPATCH_FRESH_READ_SECONDS)):
            raise ServiceValidationError(
                "The battery level hasn't been read recently, so the dispatch limits can't be checked",
                translation_domain=DOMAIN, translation_key="dispatch_battery_level_unknown",
            )
        async with self._send_lock:
            if self._stops != stops or dt_util.utcnow() >= state.ends:
                # Stopped or expired while waiting for a reading or an earlier send.
                _LOGGER.info("Battery dispatch not sent: %s while waiting",
                             "stopped" if self._stops != stops else "expired")
                return {**self.as_dict(), "response": {"dispatch": False}}
            if freeze is not None:
                state.power_watts = self._freeze_power(state)
            # A reading while queued may have reached this request's own limit.
            reason = self._limit_hit(state)
            if reason:
                raise ServiceValidationError(
                    f"Battery level {self._soc()}% is already past the {reason} limit",
                    translation_domain=DOMAIN, translation_key="dispatch_soc_limit",
                    translation_placeholders={"soc": str(self._soc()), "limit": reason},
                )
            previous = self.state
            self._starting = True
            try:
                chunk = self._chunk(state)
                result = await self.coordinator.async_send_dispatch(state.power_watts, chunk)
                self._mark_sent(chunk)
            except HomeAssistantError as err:
                if err.translation_key not in FALLBACK_KEYS or not self._fallback_allowed(state):
                    raise
                # Firmware that refuses battery commands from the key (#52):
                # this one can run through the backup reserve instead.
                result = {"dispatch": False, "not_granted": True, "fallback": "reserve"}
            finally:
                self._starting = False
            if self._stops != stops:
                # Stopped while the command was on its way; the stop's resume
                # is queued behind this lock and hands the battery back.
                _LOGGER.info("Battery dispatch stopped before it started")
                return {**self.as_dict(), "response": result}
            if self.state is not previous:
                # The old session ended on a reading during the send. Its queued
                # resume yields to the replacement only if it can still run.
                if result.get("fallback") or (previous is not None and previous.fallback):
                    reason = "reserve fallback"
                else:
                    reason = self._limit_hit(state)
                    if not reason and freeze is None and self._stale_for(state) is not None:
                        reason = "battery_level_unknown"
                if reason:
                    _LOGGER.info("Battery dispatch replacement discarded: %s (%.0f W)", reason, state.power_watts)
                    return {**self.as_dict(), "response": result}
                previous = self.state
            if result.get("fallback"):
                # Still under the lock: the old session's timer and a stop wait
                # for the reserve write, so neither acts on a half-started session.
                await self._async_fallback_reserve(state, previous)
                if self._stops != stops:
                    _LOGGER.info("Battery dispatch stopped before it started")
                    self.hass.async_create_task(self._async_restore_reserve())
                    return {**self.as_dict(), "response": result}
        # Another call in the same direction while running (a planner such as
        # Predbat re-sends its dispatch every cycle, a script re-sizes it):
        # already warned at the start. A freeze in the same direction is a
        # repeat whatever its power; so is a charge, hold or discharge.
        repeat = (previous is not None and previous.freeze == freeze
                  and (freeze is not None or _direction(previous.power_watts) == _direction(power_watts)))
        self._cancel_timers()
        self.state = state
        self._failures = 0
        self._stale_logged = False
        if previous is not None and previous.fallback and not state.fallback:
            # Commands are accepted again: the reserve goes back now (after
            # the new session is in place, as the task may start at once).
            self.hass.async_create_task(self._async_restore_reserve())
        self._unsubs = [
            async_track_time_interval(self.hass, self._async_tick,
                                      timedelta(seconds=DISPATCH_RENEW_SECONDS)),
            async_track_point_in_utc_time(self.hass, partial(self._async_at_end, state), state.ends),
            # Check the SOC limit on every reading too, not just at renewals,
            # so a target stops on the reading that reaches it.
            self.coordinator.async_add_listener(self._on_reading),
        ]
        if state.fallback:
            before = self.coordinator.reserve_by_dispatch
            _LOGGER.warning("Battery dispatch runs through the backup reserve: the firmware refuses battery "
                            "commands from this key, so %s sets the reserve to %d%% (was %s%%) until %s and "
                            "puts it back when it ends", "the charge-only freeze" if freeze else "charge_to",
                            self._fallback_target(state), before, state.ends)
        elif repeat and previous is not None and (freeze is not None or previous.power_watts == power_watts):
            _LOGGER.debug("Battery dispatch extended: %s until %s", freeze or f"{power_watts} W", state.ends)
        elif repeat:
            _LOGGER.info("Battery dispatch changed: %s W until %s", power_watts, state.ends)
        elif freeze is not None:
            _LOGGER.warning("Battery dispatch started: %s, following the readings up to %.0f W, until %s. "
                            "A dispatch overrides the backup reserve and export setting and may affect "
                            "the Powerwall warranty; use at your own risk", freeze, state.cap, state.ends)
        else:
            _LOGGER.warning("Battery dispatch started: %s W until %s. A dispatch overrides the backup "
                            "reserve and export setting and may affect the Powerwall warranty; use at "
                            "your own risk", power_watts, state.ends)
        if not repeat:
            # A freeze never turns Grid charging on: it charges from solar.
            await self._async_grid_charging_for(0 if freeze else power_watts)
        self._notify()
        self.hass.async_create_task(self.coordinator.async_request_refresh())
        return {**self.as_dict(), "response": result}

    async def async_stop(self, reason: str = "stopped") -> dict[str, Any] | None:
        """Hand the battery back to the Powerwall (also when no session is known,
        e.g. one started before a restart)."""
        self._stops += 1
        self._pending_charges.clear()
        had_session = self.state is not None
        fallback = self.state is not None and self.state.fallback is not None
        self._end(reason)
        if fallback:
            # Nothing was sent to resume from: the reserve goes back (_end).
            result: dict[str, Any] = {"resume_battery_operation": False, "fallback": "reserve"}
        else:
            async with self._send_lock:
                try:
                    result = await self.coordinator.async_send_resume()
                except HomeAssistantError as err:
                    if had_session or err.translation_key != NOT_GRANTED_KEY:
                        raise
                    # Firmware that refuses the resume refuses every dispatch too
                    # (#52): nothing of ours runs, so there's nothing to hand back.
                    _LOGGER.info("Battery resume refused by the firmware; no dispatch of ours is running")
                    result = {"resume_battery_operation": False, "not_granted": True}
        if had_session:
            _LOGGER.info("Battery dispatch ended (%s)", reason)
        self.hass.async_create_task(self.coordinator.async_request_refresh())
        return result

    async def async_shutdown(self) -> None:
        """Entry unloading: end the session and try to hand the battery back."""
        self._stops += 1
        self._pending_charges.clear()
        if self.state is None and not self._starting:
            self._cancel_timers()
            if self._grid_release_deferred:
                await self._async_release_grid_charging()
            return
        fallback = self.state is not None and self.state.fallback is not None
        self._end("unloaded", release=False)
        if fallback:
            # If this fails, it's saved and done after the next start.
            await self._async_restore_reserve()
        else:
            try:
                async with self._send_lock:
                    await self.coordinator.async_send_resume()
            except HomeAssistantError as err:
                _LOGGER.warning("Could not resume the battery while unloading: %s", scrub(err))
        # If this fails, it's saved and done after the next start.
        await self._async_release_grid_charging()

    async def async_move_to(self, target_soc: float, power_watts: float, minutes: int,
                            charge: bool, follow_load: bool = False) -> dict[str, Any]:
        """Charge (or discharge) at power_watts until the battery reaches
        target_soc, or for at most `minutes`. A discharge with follow_load
        covers what the home uses beyond solar instead, up to power_watts
        (the discharge-only freeze, ending at the target), so the battery
        doesn't export."""
        soc = self._soc()
        if soc is not None and (soc >= target_soc if charge else soc <= target_soc):
            raise ServiceValidationError(
                f"The battery is already at {soc}%",
                translation_domain=DOMAIN, translation_key="target_reached",
                translation_placeholders={"soc": str(soc), "target": str(target_soc)},
            )
        if follow_load and not charge:
            return await self.async_start(0, minutes * 60, target_soc, None, target=True,
                                          freeze="discharge_only", max_power=abs(power_watts))
        power = -abs(power_watts) if charge else abs(power_watts)
        return await self.async_start(power, minutes * 60,
                                      None if charge else target_soc,
                                      target_soc if charge else None, target=True)

    # ---- internals ----

    def _cancel_timers(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    @callback
    def _end(self, reason: str, release: bool = True) -> None:
        self._cancel_timers()
        state, self.state = self.state, None
        self._sent_at = None
        if (release and (state is not None or self._grid_release_deferred)
                and self.coordinator.grid_charging_by_dispatch):
            self.hass.async_create_task(self._async_release_grid_charging())
        if state is None:
            if self._starting:
                # Report the interrupted start without firing an ended event
                # for a session that was never installed.
                self.last_end_reason = reason
                self._notify()
            return
        if release and state.fallback and self.coordinator.reserve_by_dispatch is not None:
            self.hass.async_create_task(self._async_restore_reserve())
        self.last_end_reason = reason
        self.hass.bus.async_fire(EVENT_DISPATCH_ENDED, {
            "config_entry_id": self.coordinator.config_entry.entry_id,
            "reason": reason,
            "power_watts": state.power_watts,
            "battery_level": self._soc(),
            "freeze": state.freeze,
        })
        self._notify()

    async def _async_resume_quietly(self, reason: str) -> None:
        fallback = self.state is not None and self.state.fallback is not None
        self._end(reason)
        if not fallback:  # a fallback session sent nothing: _end puts the reserve back
            async with self._send_lock:
                if self.state is None:  # a new dispatch may have replaced this one
                    await self._async_send_resume_quietly(reason)
        await self.coordinator.async_request_refresh()

    async def _async_send_resume_quietly(self, reason: str) -> None:
        """Send a best-effort resume while holding the send lock."""
        try:
            await self.coordinator.async_send_resume()
        except HomeAssistantError as err:
            # The last command expires on its own within DISPATCH_CHUNK_SECONDS.
            _LOGGER.warning("Resume after %s failed: %s", reason, scrub(err))

    # ---- the backup reserve instead of a refused command (option) ----

    def _fallback_allowed(self, state: DispatchState) -> bool:
        """Whether a command the firmware refused can run through the backup
        reserve: the option is on, and it's charge_to or the charge-only freeze
        (a set reserve charges to a level and holds it; nothing discharges)."""
        if not self.coordinator.config_entry.options.get(CONF_DISPATCH_FALLBACK, False):
            return False
        return state.freeze == "charge_only" or (state.target and state.power_watts < 0)

    @staticmethod
    def _fallback_target(state: DispatchState) -> int:
        return int(state.max_soc) if state.max_soc is not None else 100

    async def _async_fallback_reserve(self, state: DispatchState, previous: DispatchState | None) -> None:
        """Set the backup reserve to the session's target (and remember the
        value to put back), or raise when that can't be done."""
        coordinator = self.coordinator
        target = self._fallback_target(state)
        reserve = (coordinator.data or {}).get("reserve")
        if previous is not None and previous.fallback and coordinator.reserve_by_dispatch is not None:
            before = coordinator.reserve_by_dispatch  # a repeat: the reserve is ours already
        elif isinstance(reserve, (int, float)) and not isinstance(reserve, bool):
            before = int(reserve)
        else:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_fallback_no_reserve")
        state.fallback = "reserve"
        state.fallback_at = time.monotonic()
        reading = int(reserve) if isinstance(reserve, (int, float)) and not isinstance(reserve, bool) else before
        state.fallback_stale = frozenset({before, reading})
        if state.freeze is not None:
            state.power_watts = 0.0  # nothing is sent; the Powerwall holds the level itself
        if reserve == target:
            # Already there: a repeat (ours), or the user's own setting (then
            # there is nothing to put back).
            if previous is None or not previous.fallback:
                coordinator.set_reserve_by_dispatch(None)
            return
        coordinator.set_reserve_by_dispatch(before)
        self._fallback_starting = True
        try:
            await coordinator.async_set_reserve(target, by_dispatch=True)
            state.fallback_cloud = "reserve" in coordinator.cloud_writes
        except HomeAssistantError as err:
            if previous is None or not previous.fallback:
                coordinator.set_reserve_by_dispatch(None)  # nothing of ours was written
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_fallback_failed",
                                     translation_placeholders={"error": str(err)}) from err
        finally:
            self._fallback_starting = False

    @callback
    def _fallback_kept(self, state: DispatchState) -> bool:
        """Whether the reserve still holds the session's target. Someone else
        changing it (the Tesla app, a user) ends the session, and the value
        isn't put back: the setting is theirs from now on. Through Tesla's
        cloud a reading can be late: one that still shows a value from before
        the write doesn't count for DISPATCH_FALLBACK_STALE_SECONDS."""
        data = self.coordinator.data or {}
        reserve = data.get("reserve")
        if not isinstance(reserve, (int, float)) or isinstance(reserve, bool):
            return True
        elapsed = time.monotonic() - state.fallback_at
        via_cloud = state.fallback_cloud or data.get("control_source") in ("cloud", "mixed")
        if (elapsed < DISPATCH_FALLBACK_SETTLE_SECONDS or int(reserve) == self._fallback_target(state)
                or (via_cloud and int(reserve) in state.fallback_stale
                    and elapsed < DISPATCH_FALLBACK_STALE_SECONDS)):
            return True
        _LOGGER.warning("Battery dispatch ended: the backup reserve was changed to %s%% elsewhere, so it "
                        "isn't put back", reserve)
        self.coordinator.set_reserve_by_dispatch(None)
        self._end("settings_changed")
        return False

    async def _async_restore_reserve(self) -> None:
        """Put the backup reserve back after a fallback session, unless one
        is running again or someone changed the reserve (then it's theirs)."""
        coordinator = self.coordinator
        async with self._reserve_lock:
            before = coordinator.reserve_by_dispatch
            if before is None:
                return
            if (self.state is not None and self.state.fallback) or self._fallback_starting:
                return  # a new fallback session needs it
            self._reserve_retry_at = time.monotonic() + DISPATCH_GRID_RETRY_SECONDS
            try:
                await coordinator.async_set_reserve(before, by_dispatch=True)
            except HomeAssistantError as err:
                _LOGGER.warning("Could not put the backup reserve back to %d%% after the battery dispatch "
                                "(%s); trying again in %d minutes", before, scrub(err),
                                DISPATCH_GRID_RETRY_SECONDS // 60)
                return
            coordinator.set_reserve_by_dispatch(None)
            _LOGGER.info("Backup reserve put back to %d%% after the battery dispatch", before)

    async def _async_at_end(self, state: DispatchState, _now: datetime) -> None:
        # An extension may be on its way when the timer fires. Wait for its
        # reply and only resume if this timer still owns the current session.
        async with self._send_lock:
            if self.state is not state:
                return
            self._end("completed")
            if not state.fallback:
                await self._async_send_resume_quietly("completed")
        await self.coordinator.async_request_refresh()

    # ---- grid charging for a charge (option) ----

    async def _async_grid_charging_for(self, power_watts: float) -> None:
        """A new charge turns Grid charging on (option on) or warns that it
        charges from solar only; a discharge or hold after a charge turns it
        back off."""
        coordinator = self.coordinator
        if power_watts >= 0:
            if coordinator.grid_charging_by_dispatch:
                await self._async_release_grid_charging()
            return
        # After a turn-off still under way (the end of an earlier charge).
        async with self._grid_lock:
            if coordinator.grid_charging_now() is not False:
                return  # on (perhaps by an earlier charge), or not known
            if not coordinator.config_entry.options.get(CONF_DISPATCH_GRID_CHARGING, False):
                _LOGGER.warning("Battery dispatch is charging with Grid charging off: the Powerwall "
                                "charges from solar only, not from the grid. Turn on Grid charging "
                                "to charge from the grid")
                return
            try:
                await coordinator.async_set_grid_charging(True, by_dispatch=True)
            except HomeAssistantError as err:
                _LOGGER.warning("Battery dispatch: could not turn on Grid charging (%s), so it charges "
                                "from solar only", scrub(err))
                return
        _LOGGER.info("Battery dispatch turned on Grid charging; it's turned off again when the dispatch ends")

    async def _async_release_grid_charging(self) -> None:
        """Turn off Grid charging that a charge turned on, unless a charge is
        running again or someone turned it off already. Changing the setting
        any other way clears the coordinator's flag, so it's left alone then."""
        coordinator = self.coordinator
        async with self._grid_lock:
            self._grid_release_deferred = False
            if not coordinator.grid_charging_by_dispatch:
                return
            if self._charging():
                return  # a new charge needs it
            if self._pending_charges:
                self._grid_release_deferred = True
                return  # the last pending charge rechecks, even on failure
            if coordinator.grid_charging_now() is False:
                coordinator.set_grid_charging_by_dispatch(False)  # already off
                return
            self._grid_retry_at = time.monotonic() + DISPATCH_GRID_RETRY_SECONDS
            try:
                await coordinator.async_set_grid_charging(False, by_dispatch=True)
            except HomeAssistantError as err:
                _LOGGER.warning("Could not turn Grid charging off again after the battery dispatch "
                                "(%s); trying again in %d minutes", scrub(err), DISPATCH_GRID_RETRY_SECONDS // 60)
                return
            _LOGGER.info("Grid charging turned off again after the battery dispatch")

    def _charging(self) -> bool:
        """A charge is running (not a freeze, which charges from solar only)."""
        return self.state is not None and self.state.freeze is None and self.state.power_watts < 0

    @callback
    def _on_any_reading(self) -> None:
        if (not self._charging() and self.coordinator.grid_charging_by_dispatch
                and not self._grid_lock.locked() and time.monotonic() >= self._grid_retry_at):
            self.hass.async_create_task(self._async_release_grid_charging())
        if ((self.state is None or not self.state.fallback) and not self._fallback_starting
                and self.coordinator.reserve_by_dispatch is not None
                and not self._reserve_lock.locked() and time.monotonic() >= self._reserve_retry_at):
            # Also after a restart: the saved value is put back on the first reading.
            self.hass.async_create_task(self._async_restore_reserve())

    def _level_age(self) -> float | None:
        """Seconds since the gateway last gave a battery level, or None if it
        hasn't (the coordinator records it only from a real local reading)."""
        read_at = self.coordinator.battery_level_at
        return None if read_at is None else (dt_util.utcnow() - read_at).total_seconds()

    def _stale_limit(self) -> float:
        """How old the battery level may be to start or renew on: the
        option (1-5 minutes, default 2), or 2.5 polling intervals on a slower
        poll. Read each time: the option changes without a reload."""
        minutes = self.coordinator.config_entry.options.get(CONF_DISPATCH_STALE_MINUTES)
        if isinstance(minutes, (int, float)) and not isinstance(minutes, bool):
            limit = min(max(float(minutes), DISPATCH_STALE_MINUTES_MIN), DISPATCH_STALE_MINUTES_MAX) * 60
        else:
            limit = float(DISPATCH_STALE_SECONDS)
        interval = self.coordinator.update_interval
        polls = interval.total_seconds() * DISPATCH_STALE_POLLS if interval else 0
        return max(limit, polls)

    async def _async_fresh_level(self, window: float) -> bool:
        """One extra read when the battery level is too old to go on: True if
        it's fresh now. At most DISPATCH_FRESH_READ_SECONDS, and never past
        the window left before the session would end."""
        timeout = max(1.0, min(float(DISPATCH_FRESH_READ_SECONDS), window))
        if not await self.coordinator.async_read_battery_level(timeout):
            return False
        age = self._level_age()
        fresh = age is not None and age <= self._stale_limit()
        if fresh:
            _LOGGER.debug("Battery dispatch: an extra reading gave a fresh battery level")
        return fresh

    def _stale_for(self, state: DispatchState) -> float | None:
        """Seconds since the last battery level, if it's too old to renew on;
        None while it's fresh, and always for a 0 W hold."""
        if state.power_watts == 0:
            return None
        age = self._level_age()
        if age is None:  # no reading at all: count from the session's start
            age = (dt_util.utcnow() - state.started).total_seconds()
        if age > self._stale_limit():
            return age
        self._stale_logged = False  # fresh again: a later gap is logged again
        return None

    @callback
    def _on_reading(self) -> None:
        state = self.state
        if state is not None and state.fallback:
            if self._fallback_kept(state) and self._limit_hit(state):
                self.hass.async_create_task(self._async_stop_at_limit(state))
        elif state is not None and state.freeze is not None and state.target and self._limit_hit(state):
            self.hass.async_create_task(self._async_stop_at_limit(state))
        elif state is not None and state.freeze is not None:
            # Follow the reading at once if it moves the power enough, unless
            # a command is on its way (the next reading or renewal catches up).
            power = self._freeze_power(state)
            if ((abs(power - state.power_watts) >= FREEZE_STEP_WATTS or (power == 0) != (state.power_watts == 0))
                    and not self._freeze_pending and not self._send_lock.locked()):
                self._freeze_pending = True
                self.hass.async_create_task(self._async_freeze_step(state))
        elif state is not None and self._limit_hit(state):
            self.hass.async_create_task(self._async_stop_at_limit(state))

    # ---- freeze ----

    def _freeze_power(self, state: DispatchState) -> float:
        """The power a freeze calls for now, from the last local reading: what
        the home uses beyond solar (discharge_only, positive) or the solar it
        doesn't use (charge_only, negative), up to the freeze's cap, in tens
        of watts. 0 (a hold) at its battery limit, or without a fresh reading."""
        data = self.coordinator.data or {}
        home, solar, soc = data.get("home_power"), data.get("solar_power"), self._soc()
        age = self._level_age()
        if (soc is None or age is None or age > self._stale_limit()
                or not isinstance(home, (int, float)) or not isinstance(solar, (int, float))):
            return 0.0
        if state.freeze == "discharge_only":
            if state.min_soc is not None and soc <= state.min_soc:
                return 0.0
            power = home - solar
        else:
            if state.max_soc is not None and soc >= state.max_soc:
                return 0.0
            power = solar - home
        power = round(min(max(power, 0.0), state.cap) / 10) * 10.0
        if not power:
            return 0.0
        return power if state.freeze == "discharge_only" else -power

    async def _async_freeze_step(self, state: DispatchState) -> None:
        try:
            await self._async_send_freeze(state)
        finally:
            self._freeze_pending = False

    async def _async_send_freeze(self, state: DispatchState) -> None:
        """Send a freeze's power now (a renewal, or a reading that moved it)."""
        if not self._renewal_due():
            return  # through the cloud the power follows the readings at renewals only
        age = self._level_age()
        if age is None or age > self._stale_limit():
            if not self._stale_logged:
                self._stale_logged = True
                _LOGGER.warning("Battery dispatch (%s) holds the battery: no fresh reading from the gateway",
                                state.freeze)
        else:
            self._stale_logged = False
        await self._async_renew(state)

    async def _async_stop_at_limit(self, state: DispatchState) -> bool:
        """End the session if the SOC limit is reached; True if it ended."""
        if self.state is not state:
            return False  # already ended (tick and reading can both see it)
        reason = self._limit_hit(state)
        if not reason:
            return False
        _LOGGER.info("Battery dispatch stopped: %s limit reached", reason)
        await self._async_resume_quietly("target_reached" if state.target else reason)
        return True

    async def _async_tick(self, _now: datetime) -> None:
        state = self.state
        if state is None:
            return
        if state.fallback:
            # Nothing to renew: the Powerwall charges to the reserve and holds
            # it. Only the target and the reserve itself are checked.
            if self._fallback_kept(state):
                await self._async_stop_at_limit(state)
            return
        if await self._async_stop_at_limit(state):
            return
        if (state.ends - dt_util.utcnow()).total_seconds() < 1:
            return  # the end timer handles it
        if state.freeze is not None:
            age = self._level_age()
            if state.power_watts != 0 and (age is None or age > self._stale_limit()):
                # One extra read before falling back to a hold.
                await self._async_fresh_level(DISPATCH_FRESH_READ_SECONDS)
                if self.state is not state:
                    return
            if (age := self._level_age()) is not None:
                self.coordinator.read_times.level_age(time.monotonic(), age)
            self.coordinator.sample_loop_lag()
            await self._async_send_freeze(state)
            return
        stale = self._stale_for(state)
        if stale is not None:
            # One extra read first: a late poll shouldn't end the session.
            window = self._stale_limit() + self._chunk_seconds() - stale
            if window > 0 and await self._async_fresh_level(window):
                if self.state is not state or await self._async_stop_at_limit(state):
                    return
                stale = self._stale_for(state)
        if stale is not None:
            # Without a fresh battery level the limits can't be checked, and
            # the Powerwall ignores its backup reserve during a dispatch: don't
            # renew. The last command runs out on its own; end the session
            # once it has.
            if stale >= self._stale_limit() + self._chunk_seconds():
                _LOGGER.warning("Battery dispatch ended: no battery level from the gateway for %d s",
                                stale)
                await self._async_resume_quietly("battery_level_unknown")
                return
            if not self._stale_logged:
                self._stale_logged = True
                _LOGGER.warning("Battery dispatch not renewed: no fresh battery level from the gateway "
                                "(%d s); it ends if none arrives within %d s", stale,
                                self._stale_limit() + self._chunk_seconds() - stale)
            return
        age = self._level_age()
        if age is not None:
            self.coordinator.read_times.level_age(time.monotonic(), age)
        self.coordinator.sample_loop_lag()
        if not self._renewal_due():
            return
        await self._async_renew(state)

    async def _async_renew(self, state: DispatchState) -> None:
        """Renew a fixed dispatch or freeze only while its session is current."""
        try:
            async with self._send_lock:
                # The timer may be waiting behind this renewal for the same lock.
                if self.state is not state or dt_util.utcnow() >= state.ends:
                    return
                if not self._renewal_due():
                    return  # a reading and the tick together
                # A freeze follows the latest reading, including any that
                # arrived while this renewal was waiting to send.
                power = self._freeze_power(state) if state.freeze is not None else state.power_watts
                chunk = self._chunk(state)
                await self.coordinator.async_send_dispatch(power, chunk)
                self._mark_sent(chunk)
            self._failures = 0
            if self.state is state and power != state.power_watts:
                state.power_watts = power
                self._notify()
        except HomeAssistantError as err:
            self._failures += 1
            _LOGGER.warning("Battery dispatch renewal failed (%s/%s): %s",
                            self._failures, DISPATCH_MAX_FAILURES, scrub(err))
            # After the deadline the timer owns completion and the final resume.
            if self._failures >= DISPATCH_MAX_FAILURES and self.state is state and dt_util.utcnow() < state.ends:
                self._end("connection_lost")
