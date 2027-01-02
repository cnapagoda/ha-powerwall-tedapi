"""Dispatch commands reach the gateway in order: a resume can't overtake a
renewal (or start) still on its way and then be undone by it."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events, async_fire_time_changed

from custom_components.tesla_tedapi.const import EVENT_DISPATCH_ENDED

from .test_dispatch_grid_charging import ON as GRID_CHARGING_ON, _writes as _grid_writes
from .test_storm import V1R, _setup


class Gateway:
    """Stands in for the coordinator's sends. A send can be held "on its way"
    until released; `got` is the order the gateway received them in."""

    def __init__(self) -> None:
        self.got: list[str] = []
        self.powers: list[float] = []
        self.hold: dict[str, asyncio.Event] = {}
        self.refuse_dispatch = False

    def held(self, kind: str) -> asyncio.Event:
        self.hold[kind] = asyncio.Event()
        return self.hold[kind]

    async def _send(self, kind: str) -> dict:
        refused = kind == "dispatch" and self.refuse_dispatch
        event = self.hold.pop(kind, None)
        if event is not None:
            await event.wait()
        self.got.append(kind)
        if refused:
            raise HomeAssistantError("Dispatch refused")
        return {"ok": True}

    async def dispatch(self, power_watts: float, duration_seconds: int) -> dict:
        self.powers.append(power_watts)
        return await self._send("dispatch")

    async def resume(self) -> dict:
        return await self._send("resume")


async def _session(hass: HomeAssistant, gateway: Gateway, options: dict | None = None):
    entry = await _setup(hass, V1R, options)
    coordinator = entry.runtime_data.coordinator
    coordinator.async_send_dispatch = gateway.dispatch
    coordinator.async_send_resume = gateway.resume
    return entry.runtime_data.dispatch


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _advance(hass: HomeAssistant, freezer, seconds: int) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await _settle()


async def test_stop_waits_for_a_renewal_on_its_way(hass: HomeAssistant, fake_powerwall) -> None:
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(-3000, 1800, None, None)
    release = gateway.held("dispatch")
    renewal = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()                          # the renewal is on its way
    stop = hass.async_create_task(session.async_stop("target_reached"))
    await _settle()
    assert session.state is None and gateway.got == ["dispatch"]  # resume waits
    release.set()
    await asyncio.gather(renewal, stop)
    assert gateway.got == ["dispatch", "dispatch", "resume"]  # resume last: battery handed back


async def test_renewal_queued_behind_a_stop_is_dropped(hass: HomeAssistant, fake_powerwall) -> None:
    """A renewal waiting for the lock when the session ends doesn't send."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(1000, 1800, None, None)
    release = gateway.held("dispatch")
    first = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()
    second = hass.async_create_task(session._async_tick(dt_util.utcnow()))  # waits for the lock
    await _settle()
    stop = hass.async_create_task(session._async_resume_quietly("stopped"))
    await _settle()
    release.set()
    await asyncio.gather(first, second, stop)
    assert gateway.got == ["dispatch", "dispatch", "resume"]  # the second renewal never went out


async def test_unload_waits_for_a_renewal_on_its_way(hass: HomeAssistant, fake_powerwall) -> None:
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(1000, 1800, None, None)
    release = gateway.held("dispatch")
    renewal = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()
    unload = hass.async_create_task(session.async_shutdown())
    await _settle()
    release.set()
    await asyncio.gather(renewal, unload)
    assert gateway.got[-1] == "resume"


@pytest.mark.parametrize("unload", [False, True])
async def test_stop_during_start_wins(hass: HomeAssistant, fake_powerwall, unload: bool) -> None:
    """A stop while the start command is on its way: no session is left
    running and the resume goes out after the start."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    session.last_end_reason = "completed"  # from an earlier session
    ended = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    release = gateway.held("dispatch")
    start = hass.async_create_task(session.async_start(1000, 1800, None, None))
    await _settle()
    stop = hass.async_create_task(session.async_shutdown() if unload else session.async_stop())
    await _settle()
    release.set()
    result, _ = await asyncio.gather(start, stop)
    assert gateway.got == ["dispatch", "resume"]
    assert session.state is None and result["active"] is False
    assert result["last_end_reason"] == ("unloaded" if unload else "stopped")
    assert not ended  # the start never installed a session


@pytest.mark.parametrize("refused", [False, True])
async def test_expiry_during_extension(hass: HomeAssistant, fake_powerwall, refused: bool) -> None:
    """Only a failed extension should let the old timer hand the battery back."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    ended = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    await session.async_start(0, 15, None, None)
    deadline = session.state.ends
    release = gateway.held("dispatch")
    gateway.refuse_dispatch = refused
    extension = hass.async_create_task(session.async_start(0, 3600, None, None))
    await _settle()
    assert "dispatch" not in gateway.hold  # the gateway is processing the extension
    async_fire_time_changed(hass, deadline + timedelta(milliseconds=1))
    await _settle()
    release.set()
    if refused:
        with pytest.raises(HomeAssistantError, match="Dispatch refused"):
            await extension
    else:
        assert (await extension)["active"]
    await hass.async_block_till_done()

    if refused:
        assert not session.active
        assert gateway.got == ["dispatch", "dispatch", "resume"]
        assert [event.data["reason"] for event in ended] == ["completed"]
    else:
        assert session.state.ends > deadline
        assert gateway.got == ["dispatch", "dispatch"]
        assert not ended


async def test_late_expiry_after_replacement(hass: HomeAssistant, fake_powerwall) -> None:
    """An already queued timer can run after its session was replaced."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(0, 3600, None, None)
    previous = session.state
    await session.async_start(0, 3600, None, None)
    replacement = session.state
    await session._async_at_end(previous, previous.ends)
    assert session.state is replacement
    assert gateway.got == ["dispatch", "dispatch"]
    await session._async_at_end(replacement, replacement.ends)
    assert not session.active
    assert gateway.got == ["dispatch", "dispatch", "resume"]


async def test_stop_during_extension_and_expiry(hass: HomeAssistant, fake_powerwall) -> None:
    """An explicit stop still wins and sends just one resume."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(0, 3600, None, None)
    previous = session.state
    release = gateway.held("dispatch")
    extension = hass.async_create_task(session.async_start(0, 3600, None, None))
    await _settle()
    expiry = hass.async_create_task(session._async_at_end(previous, previous.ends))
    await _settle()
    stop = hass.async_create_task(session.async_stop())
    await _settle()
    release.set()
    result, _, _ = await asyncio.gather(extension, expiry, stop)
    assert not result["active"] and not session.active
    assert session.last_end_reason == "stopped"
    assert gateway.got == ["dispatch", "dispatch", "resume"]


@pytest.mark.parametrize("freeze", [None, "discharge_only"])
async def test_queued_renewal_expires_behind_failed_extension(
    hass: HomeAssistant, fake_powerwall, freezer, freeze,
) -> None:
    """The tick at 30 s waits behind a replacement until after the 32 s deadline."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(1400 if not freeze else 0, 32, None, None, freeze=freeze)
    await _advance(hass, freezer, 29)
    release = gateway.held("dispatch")
    gateway.refuse_dispatch = True
    extension = hass.async_create_task(session.async_start(0, 3600, None, None))
    try:
        await _settle()
        assert "dispatch" not in gateway.hold
        await _advance(hass, freezer, 1)
        await _advance(hass, freezer, 3)
    finally:
        release.set()
    with pytest.raises(HomeAssistantError, match="Dispatch refused"):
        await extension
    await hass.async_block_till_done(wait_background_tasks=True)
    assert gateway.got == ["dispatch", "dispatch", "resume"]
    assert not session.active and session.last_end_reason == "completed"


@pytest.mark.parametrize("freeze", [None, "charge_only"])
async def test_expiry_during_third_failed_renewal(hass: HomeAssistant, fake_powerwall, freezer, freeze) -> None:
    """The third failure arrives after expiry. The timer still sends one resume."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    ended = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    await session.async_start(0, 92, None, None, freeze=freeze)
    gateway.refuse_dispatch = True
    for _ in range(2):
        await _advance(hass, freezer, 30)
        await hass.async_block_till_done(wait_background_tasks=True)
    release = gateway.held("dispatch")
    try:
        await _advance(hass, freezer, 30)
        assert "dispatch" not in gateway.hold
        await _advance(hass, freezer, 3)
    finally:
        release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert gateway.got == ["dispatch"] * 4 + ["resume"]
    assert [event.data["reason"] for event in ended] == ["completed"]
    assert not session.active


@pytest.mark.parametrize("unload", [False, True])
async def test_stop_cancels_queued_extension(hass: HomeAssistant, fake_powerwall, freezer, unload: bool) -> None:
    """A stop overtakes an extension still waiting for the previous renewal."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(0, 32, None, None)
    release = gateway.held("dispatch")
    try:
        await _advance(hass, freezer, 30)
        assert "dispatch" not in gateway.hold
        extension = hass.async_create_task(session.async_start(0, 3600, None, None))
        await _settle()
        await _advance(hass, freezer, 3)
        stop = hass.async_create_task(session.async_shutdown() if unload else session.async_stop())
        await _settle()
    finally:
        release.set()
    result, _ = await asyncio.gather(extension, stop)
    await _advance(hass, freezer, 30)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not result["active"] and not session.active
    assert session.last_end_reason == ("unloaded" if unload else "stopped")
    assert gateway.got == ["dispatch", "dispatch", "resume"]


async def test_natural_expiry_allows_queued_extension(hass: HomeAssistant, fake_powerwall) -> None:
    """A timer that got the lock first doesn't cancel the incoming request."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(0, 3600, None, None)
    previous = session.state
    release = gateway.held("dispatch")
    tick = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()
    expiry = hass.async_create_task(session._async_at_end(previous, previous.ends))
    await _settle()
    extension = hass.async_create_task(session.async_start(0, 3600, None, None))
    await _settle()
    release.set()
    _, _, result = await asyncio.gather(tick, expiry, extension)
    assert result["active"] and session.state is not previous
    assert gateway.got == ["dispatch", "dispatch", "resume", "dispatch"]


async def test_queued_start_survives_connection_loss(hass: HomeAssistant, fake_powerwall) -> None:
    """The third failed renewal ends the old session, not a queued retry."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(0, 3600, None, None)
    gateway.refuse_dispatch = True
    for _ in range(2):
        await session._async_tick(dt_util.utcnow())
    release = gateway.held("dispatch")
    tick = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()
    retry = hass.async_create_task(session.async_start(0, 3600, None, None))
    await _settle()
    gateway.refuse_dispatch = False
    release.set()
    await tick
    assert (await retry)["active"]
    assert session.last_end_reason == "connection_lost"
    assert gateway.got == ["dispatch"] * 5


@pytest.mark.parametrize("power", [1000, -1000])
async def test_queued_start_after_charge_limit(hass: HomeAssistant, fake_powerwall, power: int) -> None:
    """The old charge's limit permits a discharge but rules out another charge."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(-1000, 3600, None, 80)
    release = gateway.held("dispatch")
    tick = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()
    start = hass.async_create_task(session.async_start(power, 3600, None, 80))
    await _settle()
    session.coordinator.data["battery_level"] = 80
    session._on_reading()
    await _settle()
    release.set()
    await tick
    if power < 0:
        with pytest.raises(HomeAssistantError, match="max_soc"):
            await start
    else:
        assert (await start)["active"]
    await hass.async_block_till_done()
    assert session.last_end_reason == "max_soc"
    if power < 0:
        assert not session.active
        assert gateway.got == ["dispatch", "dispatch", "resume"]
    else:
        assert session.state.power_watts == 1000
        assert gateway.got == ["dispatch"] * 3


async def test_extension_expires_in_queue(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """A short replacement that timed out in the queue must never reach the gateway."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(0, 3600, None, None)
    previous = session.state
    release = gateway.held("dispatch")
    tick = hass.async_create_task(session._async_tick(dt_util.utcnow()))
    await _settle()
    extension = hass.async_create_task(session.async_start(1000, 1, None, None))
    await _settle()
    freezer.tick(timedelta(seconds=2))
    release.set()
    _, result = await asyncio.gather(tick, extension)
    assert result["response"] == {"dispatch": False}
    assert session.state is previous
    assert gateway.got == ["dispatch", "dispatch"]


@pytest.mark.parametrize("power", [1000, -1000])
async def test_charge_limit_during_replacement_send(hass: HomeAssistant, fake_powerwall, power: int, caplog) -> None:
    """Only the replacement's own limit should prevent an accepted start."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(-1000, 3600, None, 80)
    caplog.set_level(logging.INFO)
    release = gateway.held("dispatch")
    start = hass.async_create_task(session.async_start(power, 3600, None, 80))
    try:
        await _settle()
        assert "dispatch" not in gateway.hold
        session.coordinator.data["battery_level"] = 80
        session._on_reading()
        await _settle()
        assert session.last_end_reason == "max_soc"
    finally:
        release.set()
    result = await start
    await hass.async_block_till_done()
    if power > 0:
        assert result["active"] and session.state.power_watts == power
        assert gateway.got == ["dispatch", "dispatch"]
        assert "Battery dispatch replacement discarded" not in caplog.text
    else:
        assert not result["active"] and not session.active
        assert gateway.got == ["dispatch", "dispatch", "resume"]
        assert "Battery dispatch replacement discarded: max_soc" in caplog.text


@pytest.mark.parametrize(("power", "freeze"), [(0, None), (0, "charge_only"), (1000, None)])
async def test_stale_session_ends_during_replacement_send(
    hass: HomeAssistant, fake_powerwall, power: int, freeze, caplog,
) -> None:
    """A hold or freeze can survive stale readings. A fixed discharge cannot."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    await session.async_start(-1000, 3600, None, 80)
    caplog.set_level(logging.INFO)
    release = gateway.held("dispatch")
    start = hass.async_create_task(session.async_start(power, 3600, None, None, freeze=freeze))
    try:
        await _settle()
        assert "dispatch" not in gateway.hold
        if freeze:
            assert gateway.powers[-1] < 0
        session.coordinator.battery_level_at = dt_util.utcnow() - timedelta(hours=1)
        tick = hass.async_create_task(session._async_tick(dt_util.utcnow()))
        await _settle()
        assert session.last_end_reason == "battery_level_unknown"
    finally:
        release.set()
    result, _ = await asyncio.gather(start, tick)
    if power:
        assert not result["active"] and not session.active
        assert gateway.got == ["dispatch", "dispatch", "resume"]
        assert "Battery dispatch replacement discarded: battery_level_unknown" in caplog.text
    else:
        assert result["active"] and session.state.freeze == freeze
        assert gateway.got == ["dispatch", "dispatch"]
        assert "Battery dispatch replacement discarded" not in caplog.text


@pytest.mark.parametrize(("waiting", "outcome", "commands"), [
    # Normal battery operation can resume while the new charge waits for a reading.
    ("reading", "accepted", ["dispatch", "resume", "dispatch"]),
    ("reading", "refused", ["dispatch", "resume", "dispatch"]),
    ("reading", "cancelled", ["dispatch", "resume"]),
    # A renewal is already on its way ahead of the queued replacement.
    ("queued", "accepted", ["dispatch", "dispatch", "dispatch"]),
    ("queued", "refused", ["dispatch", "dispatch", "dispatch", "resume"]),
    ("queued", "cancelled", ["dispatch", "dispatch", "resume"]),
    ("sending", "accepted", ["dispatch", "dispatch"]),
    ("sending", "refused", ["dispatch", "dispatch", "resume"]),
    ("sending", "cancelled", ["dispatch", "resume"]),
])
async def test_grid_charging_during_charge_replacement(
    hass: HomeAssistant, fake_powerwall, waiting: str, outcome: str, commands: list[str],
) -> None:
    """Keep Grid charging on across an 80% to 90% handover, unless the new charge fails."""
    gateway = Gateway()
    session = await _session(hass, gateway, GRID_CHARGING_ON)
    await session.async_start(-1000, 3600, None, 80)
    await hass.async_block_till_done()
    assert _grid_writes() == [True]
    coordinator = session.coordinator
    tick = None
    if waiting == "reading":
        coordinator.battery_level_at = dt_util.utcnow() - timedelta(hours=1)
        release = asyncio.Event()

        async def read_level(timeout: float) -> bool:
            await release.wait()
            coordinator.battery_level_at = dt_util.utcnow()
            return True

        coordinator.async_read_battery_level = read_level
    else:
        release = gateway.held("dispatch")
        if waiting == "queued":
            tick = hass.async_create_task(session._async_tick(dt_util.utcnow()))
            await _settle()
    gateway.refuse_dispatch = outcome == "refused"
    replacement = hass.async_create_task(session.async_start(-2000, 3600, None, 90))
    try:
        await _settle()
        assert not replacement.done() and "dispatch" not in gateway.hold
        coordinator.data["battery_level"] = 80
        coordinator.battery_level_at = dt_util.utcnow()
        session._on_reading()
        await _settle()
        assert session.last_end_reason == "max_soc"
        session._on_any_reading()
        await _settle()
        assert _grid_writes() == [True]
        assert session._grid_release_deferred
        assert gateway.got == (["dispatch", "resume"] if waiting == "reading" else ["dispatch"])
        if outcome == "cancelled":
            # Cancel the task itself, without calling the integration's stop action.
            replacement.cancel()
            with pytest.raises(asyncio.CancelledError):
                await replacement
            assert _grid_writes() == [True, False]
    finally:
        release.set()
    if tick:
        await tick
    if outcome == "refused":
        with pytest.raises(HomeAssistantError, match="Dispatch refused"):
            await replacement
        assert _grid_writes() == [True, False]
    elif outcome == "accepted":
        assert (await replacement)["active"]
    await hass.async_block_till_done()
    assert gateway.got == commands
    # The fake records attempted sends even when cancelled before delivery.
    attempts = [-1000, -1000] if waiting == "queued" else [-1000]
    if outcome != "cancelled" or waiting == "sending":
        attempts.append(-2000)
    assert gateway.powers == attempts
    assert not session._pending_charges and not session._grid_release_deferred
    assert not session._starting
    if outcome == "accepted":
        assert session.state.max_soc == 90
        assert _grid_writes() == [True]
        assert coordinator.grid_charging_by_dispatch
        await session.async_stop()
        await hass.async_block_till_done()
        assert gateway.got == [*commands, "resume"]
    assert not session.active
    assert _grid_writes() == [True, False]
    assert not coordinator.grid_charging_by_dispatch


async def test_cancelling_one_of_two_pending_charges(hass: HomeAssistant, fake_powerwall) -> None:
    """Cancelling one queued charge must leave Grid charging on for the other."""
    gateway = Gateway()
    session = await _session(hass, gateway, GRID_CHARGING_ON)
    await session.async_start(-1000, 3600, None, 80)
    await hass.async_block_till_done()
    async with session._send_lock:
        first = hass.async_create_task(session.async_start(-1500, 3600, None, 85))
        second = hass.async_create_task(session.async_start(-2000, 3600, None, 90))
        await _settle()
        session.coordinator.data["battery_level"] = 80
        session._on_reading()
        await _settle()
        assert session._grid_release_deferred
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert _grid_writes() == [True]
        assert len(session._pending_charges) == 1
    assert (await second)["active"]
    await hass.async_block_till_done()
    assert gateway.powers == [-1000, -2000]
    assert gateway.got == ["dispatch", "dispatch"]
    assert _grid_writes() == [True]
    assert not session._pending_charges and not session._grid_release_deferred
    await session.async_stop()
    await hass.async_block_till_done()
    assert gateway.got == ["dispatch", "dispatch", "resume"]
    assert _grid_writes() == [True, False]


@pytest.mark.parametrize("action", ["stop", "stop_pending_charge", "unload_pending_charge"])
async def test_stop_while_start_waits_for_fresh_level(hass: HomeAssistant, fake_powerwall, action: str) -> None:
    """A stop before the extra battery reading returns cancels the pending start."""
    gateway = Gateway()
    session = await _session(hass, gateway, GRID_CHARGING_ON)
    coordinator = session.coordinator
    if action != "stop":
        await session.async_start(-1000, 3600, None, 80)
        await hass.async_block_till_done()
        assert _grid_writes() == [True]
    coordinator.battery_level_at = dt_util.utcnow() - timedelta(hours=1)
    release = asyncio.Event()

    async def read_level(timeout: float) -> bool:
        await release.wait()
        coordinator.battery_level_at = dt_util.utcnow()
        return True

    with patch.object(coordinator, "async_read_battery_level", side_effect=read_level) as read:
        start = hass.async_create_task(session.async_start(-1000, 3600, None, 90))
        try:
            await _settle()
            read.assert_awaited_once()
            if action != "stop":
                coordinator.data["battery_level"] = 80
                session._on_reading()
                await _settle()
                assert not session.active and _grid_writes() == [True]
            if action == "unload_pending_charge":
                await session.async_shutdown()
            else:
                await session.async_stop()
            if action != "stop":
                # Restore immediately, before the cancelled start's read finishes.
                await _settle()
                async with session._grid_lock:
                    assert _grid_writes() == [True, False]
        finally:
            release.set()
        result = await start
    assert not result["active"] and not session.active
    if action == "stop":
        assert gateway.got == ["resume"]
    else:
        assert gateway.powers == [-1000]


@pytest.mark.parametrize("renew", [False, True])
@pytest.mark.parametrize(("level", "expected"), [(20, 0), (50, 600)])
async def test_freeze_uses_reading_at_send(
    hass: HomeAssistant, fake_powerwall, renew: bool, level: int, expected: int,
) -> None:
    """While waiting for the lock, demand falls or the battery reaches its floor."""
    gateway = Gateway()
    session = await _session(hass, gateway)
    data = session.coordinator.data
    data.update(home_power=3000, solar_power=1000, battery_level=50)
    if renew:
        await session.async_start(0, 3600, 20, None, freeze="discharge_only")
        assert gateway.powers == [2000]
    async with session._send_lock:
        send = hass.async_create_task(session._async_tick(dt_util.utcnow()) if renew else
                                      session.async_start(0, 3600, 20, None, freeze="discharge_only"))
        await _settle()
        assert not send.done()
        data.update(home_power=1600, battery_level=level)
    await send
    assert gateway.powers[-1] == expected
    assert session.state.power_watts == expected
