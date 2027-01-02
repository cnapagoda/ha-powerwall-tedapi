"""Go off-grid and reconnect (local, signed v1r): checks before and after each
command, automatic reconnect, and a run that survives a reload."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import time
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.tesla_tedapi.const import DOMAIN, EVENT_OFF_GRID_ENDED

from .conftest import DIN, local
from .test_storm import V1R, WIFI, _eid, _refresh, _setup


async def _go(hass: HomeAssistant, **data) -> dict:
    return await hass.services.async_call(DOMAIN, "go_off_grid", {"confirm": True, **data},
                                          blocking=True, return_response=True)


def _grid_attrs(hass: HomeAssistant) -> dict:
    return dict(hass.states.get(_eid(hass, "binary_sensor", "grid_connected")).attributes)


def _islands(fake) -> list:
    return [w for w in local(fake).writes if w[0] == "island"]


async def _started_ago(entry, *, minutes: int) -> None:
    """The saved run as if it had started that long ago."""
    session = entry.runtime_data.off_grid
    session.state.started -= timedelta(minutes=minutes)
    await session._store.async_save(session._state_to_save())


def _unload_at_the_read(session):
    """A grid status read during which the entry unloads (the gateway
    connection is closed by then, so it has no answer)."""
    async def read() -> None:
        session.async_shutdown()

    return patch.object(session.coordinator, "async_read_grid_status", side_effect=read)


async def test_go_off_grid_and_reconnect(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_OFF_GRID_ENDED)

    response = await _go(hass, duration_minutes=60)
    await hass.async_block_till_done()
    assert _islands(fake_powerwall) == [("island", 6)]
    assert response["grid_status"] == "DOWN"
    attrs = _grid_attrs(hass)
    assert attrs["off_grid_run"] is True
    assert attrs["reconnect_at"] is not None
    assert attrs["reconnect_below"] == 20.0  # the backup reserve
    assert hass.states.get(_eid(hass, "binary_sensor", "grid_connected")).state == "off"

    response = await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    assert response["grid_status"] == "SYNCING"
    assert _islands(fake_powerwall)[-1] == ("island", 1)
    assert _grid_attrs(hass)["off_grid_run"] is False
    assert _grid_attrs(hass)["last_end_reason"] == "requested"
    assert [e.data["reason"] for e in events] == ["requested"]


async def test_go_off_grid_needs_confirm(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "go_off_grid", {"confirm": False}, blocking=True)
    assert _islands(fake_powerwall) == []


async def test_go_off_grid_needs_v1r(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, WIFI)
    with pytest.raises(ServiceValidationError):
        await _go(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True)


async def test_go_off_grid_only_from_the_grid(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    fake_powerwall.grid = "DOWN"
    await _refresh(hass, entry)
    with pytest.raises(ServiceValidationError):
        await _go(hass)
    assert _islands(fake_powerwall) == []


async def test_go_off_grid_refused_on_low_battery(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)  # battery 50 %
    with pytest.raises(ServiceValidationError):
        await _go(hass, min_soc=60)
    assert _islands(fake_powerwall) == []


async def test_go_off_grid_refused_by_gateway(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    fake_powerwall.contactor_answers = False
    with pytest.raises(HomeAssistantError):
        await _go(hass)
    assert _grid_attrs(hass)["off_grid_run"] is False


async def test_go_off_grid_not_confirmed_is_taken_back(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    fake_powerwall.contactor_moves = False
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0), \
            pytest.raises(HomeAssistantError):
        await _go(hass)
    assert _islands(fake_powerwall) == [("island", 6), ("island", 1)]
    assert _grid_attrs(hass)["off_grid_run"] is False


async def test_reconnect_not_confirmed(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    await _go(hass)
    fake_powerwall.contactor_moves = False
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0), \
            pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True)
    assert _grid_attrs(hass)["off_grid_run"] is True


async def test_reconnects_at_the_end(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_OFF_GRID_ENDED)
    await _go(hass, duration_minutes=30)
    entry.runtime_data.off_grid.state.ends = dt_util.utcnow() - timedelta(seconds=1)
    await _refresh(hass, entry)
    assert _islands(fake_powerwall)[-1] == ("island", 1)
    assert [e.data["reason"] for e in events] == ["completed"]


async def test_reconnects_on_low_battery(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_OFF_GRID_ENDED)
    await _go(hass, min_soc=40)
    fake_powerwall.soe = 42.0  # 39 % on the app scale
    await _refresh(hass, entry)
    assert _islands(fake_powerwall)[-1] == ("island", 1)
    assert [e.data["reason"] for e in events] == ["min_soc"]


async def test_reconnected_elsewhere(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_OFF_GRID_ENDED)
    await _go(hass)
    session = entry.runtime_data.off_grid
    session.state.started -= timedelta(minutes=5)
    fake_powerwall.grid = "UP"  # e.g. reconnected in the Tesla app
    await _refresh(hass, entry)
    assert session.state is None
    assert _islands(fake_powerwall) == [("island", 6)]
    assert [e.data["reason"] for e in events] == ["reconnected_elsewhere"]


async def test_failed_reconnect_raises_repair_and_retries(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    await _go(hass, duration_minutes=30)
    session = entry.runtime_data.off_grid
    session.state.ends = dt_util.utcnow() - timedelta(seconds=1)
    fake_powerwall.contactor_answers = False
    await _refresh(hass, entry)
    issue_id = f"off_grid_reconnect_failed_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert session.state is not None

    # Not again before the retry time.
    tries = len(_islands(fake_powerwall))
    await _refresh(hass, entry)
    assert len(_islands(fake_powerwall)) == tries

    fake_powerwall.contactor_answers = True
    session._retry_at = 0
    await _refresh(hass, entry)
    assert session.state is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_reconnect_error_inside_the_connection_raises_the_repair(hass: HomeAssistant, fake_powerwall) -> None:
    """The automatic reconnect failing with an error from pypowerwall (not a
    refusal) used to raise no repair."""
    entry = await _setup(hass, V1R)
    await _go(hass, duration_minutes=30)
    session = entry.runtime_data.off_grid
    session.state.ends = dt_util.utcnow() - timedelta(seconds=1)
    with patch.object(local(fake_powerwall), "reconnect_grid", side_effect=ConnectionError("no answer")):
        await _refresh(hass, entry)
        assert ir.async_get(hass).async_get_issue(
            DOMAIN, f"off_grid_reconnect_failed_{entry.entry_id}") is not None
        assert session.state is not None and session._retry_at is not None
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True)
        assert err.value.translation_key == "contactor_refused"
    with patch.object(local(fake_powerwall), "schedule_max_backup", side_effect=TimeoutError("slow")), \
            pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "start_max_backup", {"duration_minutes": 60}, blocking=True)
    assert err.value.translation_key == "backup_event_refused"


async def test_run_survives_a_reload(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    await _go(hass, duration_minutes=30, min_soc=10)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = entry.runtime_data.off_grid.state
    assert state is not None and state.min_soc == 10 and state.ends is not None
    assert _grid_attrs(hass)["off_grid_run"] is True

    # Back on the grid by the next load: the saved run is dropped.
    fake_powerwall.grid = "UP"
    await _started_ago(entry, minutes=5)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.off_grid.state is None
    assert _grid_attrs(hass)["off_grid_run"] is False


async def test_removing_the_entry_forgets_the_run(hass: HomeAssistant, fake_powerwall, hass_storage) -> None:
    entry: MockConfigEntry = await _setup(hass, V1R)
    await _go(hass)
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{entry.entry_id}.off_grid"
    assert key in hass_storage
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_take_back_failure_is_logged(hass: HomeAssistant, fake_powerwall, caplog) -> None:
    await _setup(hass, V1R)
    fake_powerwall.contactor_moves = False
    pw = local(fake_powerwall)
    pw.reconnect_grid = lambda: None  # the take-back is refused
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0), \
            pytest.raises(HomeAssistantError):
        await _go(hass)
    assert "Could not take back the off-grid request" in caplog.text


async def test_waits_between_status_reads(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    fake_powerwall.contactor_moves = False
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0.05), \
            patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_POLL_SECONDS", 0.01), \
            pytest.raises(HomeAssistantError):
        await _go(hass)


async def test_broken_saved_run_is_dropped(hass: HomeAssistant, fake_powerwall, hass_storage) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R, minor_version=2)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.off_grid"] = {
        "version": 1, "key": f"{DOMAIN}.{entry.entry_id}.off_grid", "data": {"started": "not a time"}}
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.off_grid.state is None


async def test_end_timer_reconnects(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_OFF_GRID_ENDED)
    await _go(hass, duration_minutes=1)
    session = entry.runtime_data.off_grid
    session.state.ends = dt_util.utcnow() - timedelta(seconds=1)
    session._at_end(dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [e.data["reason"] for e in events] == ["completed"]


async def test_no_battery_check_without_readings(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    await _go(hass, min_soc=45)
    entry.runtime_data.coordinator.data["local_ok"] = False
    session = entry.runtime_data.off_grid
    assert session._soc() is None
    session._check()
    assert session.state is not None
    await session._async_end("requested")
    await session._async_end("requested")  # nothing left to end


# ---- 2.13.0: an unload ends the wait for the contactor ----

async def test_unload_during_the_automatic_reconnect_is_not_a_failure(
        hass: HomeAssistant, fake_powerwall, caplog: pytest.LogCaptureFixture) -> None:
    """The wait went on for 90 s against a closed connection, then logged a
    failed reconnect, with a retry and a repair, although the grid was back.
    Now it ends with the unload, and the next load finds the grid up."""
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_OFF_GRID_ENDED)
    await _go(hass, duration_minutes=30)
    await _started_ago(entry, minutes=5)
    session = entry.runtime_data.off_grid
    with _unload_at_the_read(session), caplog.at_level("INFO"):
        await session._async_auto_reconnect("completed")
    assert _islands(fake_powerwall)[-1] == ("island", 1)
    assert "Unloaded during the grid reconnect" in caplog.text
    assert "Automatic grid reconnect" not in caplog.text
    assert session._retry_at is None and session._busy is False
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"off_grid_reconnect_failed_{entry.entry_id}") is None
    assert session.state is not None and events == []  # the run stays saved

    # A reconnect that hadn't been sent yet isn't sent after the unload.
    sent = len(_islands(fake_powerwall))
    await session._async_auto_reconnect("completed")
    assert len(_islands(fake_powerwall)) == sent

    fake_powerwall.grid = "UP"  # synced back meanwhile
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.off_grid.state is None
    assert [e.data["reason"] for e in events] == ["reconnected_elsewhere"]


async def test_unload_ends_a_reconnect_wait_at_once(hass: HomeAssistant, fake_powerwall) -> None:
    """A reconnect_grid call waiting for the Powerwall fails with its own
    message when the entry unloads, and not after the rest of the 90 s."""
    entry = await _setup(hass, V1R)
    await _go(hass)
    fake_powerwall.contactor_moves = False  # accepted, and the grid stays down
    call = hass.async_create_task(hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True))
    await asyncio.sleep(0.2)  # into the wait between two status reads
    started = time.monotonic()
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(HomeAssistantError) as err:
        await call
    assert err.value.translation_key == "off_grid_wait_unloaded"
    assert time.monotonic() - started < 3


async def test_unload_right_after_go_off_grid_keeps_the_run(hass: HomeAssistant, fake_powerwall,
                                                            hass_storage) -> None:
    """The command was accepted and the entry unloaded before the Powerwall
    was seen off-grid: the run is saved (not taken back over a closed
    connection), so the next load watches it and reconnects as asked."""
    entry = await _setup(hass, V1R)
    fake_powerwall.contactor_moves = False
    with _unload_at_the_read(entry.runtime_data.off_grid), pytest.raises(HomeAssistantError) as err:
        await _go(hass, duration_minutes=30, min_soc=25)
    assert err.value.translation_key == "off_grid_wait_unloaded"
    assert _islands(fake_powerwall) == [("island", 6)]
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}.off_grid"]["data"]
    assert saved["min_soc"] == 25 and saved["ends"] is not None
    assert entry.runtime_data.off_grid.starting is False

    # Loaded again while the grid is still up: the contactor may yet open,
    # so the run is kept for now.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    session = entry.runtime_data.off_grid
    assert session.state is not None and session.state.min_soc == 25
    # Still up after the time a contactor takes: there is no run.
    session.state.started -= timedelta(minutes=2)
    await _refresh(hass, entry)
    assert session.state is None and session.last_end_reason == "reconnected_elsewhere"


# ---- black start: for a gateway that accepts go off-grid and stays on the grid ----


async def test_black_start_only_when_asked_for_and_needed(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    # The contactor opens: no black start, also when asked for.
    response = await _go(hass, black_start=True)
    assert local(fake_powerwall).writes == [("island", 6)] and "black_start" not in response


async def test_black_start_after_a_gateway_that_stays_on_the_grid(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    fake_powerwall.contactor_moves = False
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0.05), \
            patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_POLL_SECONDS", 0.01):
        response = await _go(hass, duration_minutes=30, black_start=True)
    await hass.async_block_till_done()
    assert local(fake_powerwall).writes == [("island", 6), ("black_start",)]
    assert response["black_start"] is True and response["grid_status"] == "DOWN"
    assert _grid_attrs(hass)["off_grid_run"] is True and _grid_attrs(hass)["reconnect_at"] is not None
    assert entry.runtime_data.coordinator.command_results["black_start"]["accepted"] == 1


async def test_black_start_that_changes_nothing_is_taken_back(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    fake_powerwall.contactor_moves = fake_powerwall.black_start_moves = False
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0), \
            pytest.raises(HomeAssistantError) as err:
        await _go(hass, black_start=True)
    assert err.value.translation_key == "off_grid_black_start_failed"
    assert local(fake_powerwall).writes == [("island", 6), ("black_start",), ("island", 1)]
    assert _grid_attrs(hass)["off_grid_run"] is False


async def test_black_start_refused_by_the_gateway(hass: HomeAssistant, fake_powerwall, caplog) -> None:
    from aiopytedapi import NotSupportedError  # noqa: PLC0415

    entry = await _setup(hass, V1R)
    fake_powerwall.contactor_moves = False
    fake_powerwall.black_start_error = NotSupportedError(12, "not implemented")
    with patch("custom_components.tesla_tedapi.off_grid.CONTACTOR_WAIT_SECONDS", 0), \
            pytest.raises(HomeAssistantError) as err:
        await _go(hass, black_start=True)
    assert err.value.translation_key == "off_grid_black_start_failed"
    assert "The black start request failed" in caplog.text
    # Not waited for again; the off-grid request is taken back.
    assert local(fake_powerwall).writes == [("island", 6), ("black_start",), ("island", 1)]
    results = entry.runtime_data.coordinator.command_results["black_start"]
    assert results["not_accepted"] == 1 and results["last_not_accepted"]["result"] == "refused"


async def test_black_start_needs_the_signed_connection(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    local(fake_powerwall).tedapi_mode = "full"  # failed over to the read-only Wi-Fi connection
    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_send_black_start()
    assert err.value.translation_key == "black_start_needs_local"
    assert local(fake_powerwall).writes == []


async def test_two_go_off_grid_calls_at_once_leave_one_run(hass: HomeAssistant, fake_powerwall) -> None:
    """The second call waits for the first and replaces its run: one listener
    and one timer stay, not the first call's as well."""
    entry = await _setup(hass, V1R)
    session, coordinator = entry.runtime_data.off_grid, entry.runtime_data.coordinator
    listeners = len(coordinator._listeners)
    gate = asyncio.Event()
    save = session._async_save_run
    saving: list[int] = []

    async def slow_save(*args):
        saving.append(1)
        await gate.wait()
        await save(*args)

    with patch.object(session, "_async_save_run", slow_save):
        first = hass.async_create_task(session.async_go_off_grid(60, None))
        second = hass.async_create_task(session.async_go_off_grid(30, None))
        for _ in range(100):   # the first is about to save its run; the second must not be
            await asyncio.sleep(0.01)
            if len(saving) == 2:
                break
        assert len(saving) == 1
        gate.set()
        await asyncio.gather(first, second)
    await hass.async_block_till_done()
    assert len(session._unsubs) == 2
    assert len(coordinator._listeners) == listeners + 1
    assert session.state is not None and session.state.ends is not None
    assert session.state.ends - session.state.started <= timedelta(minutes=31)
