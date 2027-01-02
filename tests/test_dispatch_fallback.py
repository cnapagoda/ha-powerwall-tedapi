"""2.11.0 (#52): option "Backup reserve when the firmware refuses dispatch".
Powerwall 3 firmware 27.2.0 refuses battery dispatch and resume from a
registered key but still takes settings: charge_to and the charge-only
freeze then run through the backup reserve, which is put back at the end."""
from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.tesla_tedapi.const import CONF_DISPATCH_FALLBACK, DOMAIN, EVENT_DISPATCH_ENDED

from .conftest import DIN, FakePowerwall, cloud, local
from .test_dispatch_paths import NOT_GRANTED, _tick
from .test_storm import ACCOUNT, V1R, _refresh, _setup

ON = {CONF_DISPATCH_FALLBACK: True}


def _reserve_writes() -> list[int]:
    return [value for pw in FakePowerwall.instances for key, value in pw.writes if key == "reserve"]


async def _charge_to(hass: HomeAssistant, target: int = 80, minutes: int = 60) -> dict:
    response = await hass.services.async_call(
        DOMAIN, "charge_to", {"target_soc": target, "power_watts": 3000, "max_minutes": minutes},
        blocking=True, return_response=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    return response


async def _resume(hass: HomeAssistant) -> dict:
    response = await hass.services.async_call(DOMAIN, "resume_battery_operation", {},
                                              blocking=True, return_response=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    return response


async def test_off_by_default_the_refusal_stands(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), pytest.raises(HomeAssistantError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "battery_commands_not_granted"
    assert _reserve_writes() == []


async def test_charge_to_runs_through_the_reserve(hass: HomeAssistant, fake_powerwall, caplog,
                                                  hass_storage) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    events = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    active = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_dispatch_active")
    assert coordinator.data["reserve"] == 20
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED) as refused:
        response = await _charge_to(hass, 80)
        assert response["active"] is True and response["fallback"] == "reserve"
        assert response["response"] == {"dispatch": False, "not_granted": True, "fallback": "reserve"}
        assert _reserve_writes() == [80] and coordinator.data["reserve"] == 80
        assert coordinator.reserve_by_dispatch == 20
        assert hass.states.get(active).state == "on"
        assert hass.states.get(active).attributes["fallback"] == "reserve"
        assert "runs through the backup reserve" in caplog.text
        # The repair for the refusal stays up: the firmware still refuses.
        # Saved, so a restart puts the reserve back.
        await coordinator.async_save_state()
        assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["reserve_by_dispatch"] == 20
        # A planner re-sending its charge: the firmware is asked again (it may
        # accept by now), the reserve isn't written again.
        await _charge_to(hass, 80)
        assert _reserve_writes() == [80] and refused.call_count == 2
        # Renewals send nothing.
        await _tick(hass, 30)
        await _tick(hass, 30)
        assert refused.call_count == 2
        # The target is reached: the reserve goes back, nothing is resumed.
        FakePowerwall.soe = 100.0
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert session.state is None and session.last_end_reason == "target_reached"
    assert _reserve_writes() == [80, 20] and coordinator.reserve_by_dispatch is None
    assert [e.data["reason"] for e in events] == ["target_reached"]
    assert pw.resumes == 0
    assert hass.states.get(active).state == "off"
    assert "Backup reserve put back to 20%" in caplog.text


async def test_freeze_charge_only_holds_at_100_until_stopped(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator = entry.runtime_data.coordinator
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        response = await hass.services.async_call(
            DOMAIN, "freeze_battery", {"direction": "charge_only", "duration_seconds": 3600},
            blocking=True, return_response=True)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert response["fallback"] == "reserve" and response["freeze"] == "charge_only"
        assert response["power_watts"] == 0  # nothing is sent
        assert _reserve_writes() == [100] and coordinator.reserve_by_dispatch == 20
        await _tick(hass, 30)
        # Stopping puts the reserve back without a resume command.
        response = await _resume(hass)
    assert response == {"response": {"resume_battery_operation": False, "fallback": "reserve"}}
    assert _reserve_writes() == [100, 20] and coordinator.reserve_by_dispatch is None
    assert pw.resumes == 0

    # discharge_only has no equivalent: the refusal stands.
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "freeze_battery",
                                       {"direction": "discharge_only", "duration_seconds": 600}, blocking=True)
    assert err.value.translation_key == "battery_commands_not_granted"
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "discharge_to",
                                       {"target_soc": 30, "power_watts": 3000, "max_minutes": 60}, blocking=True)
    assert err.value.translation_key == "battery_commands_not_granted"
    assert _reserve_writes() == [100, 20]


async def test_a_reserve_changed_elsewhere_ends_it_without_putting_it_back(hass: HomeAssistant, fake_powerwall,
                                                                            caplog) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    events = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch("custom_components.tesla_tedapi.dispatch.DISPATCH_FALLBACK_SETTLE_SECONDS", 0):
        await _charge_to(hass, 80)
        assert session.state is not None
        pw.settings["reserve"] = 50  # the Tesla app, say
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert session.state is None and session.last_end_reason == "settings_changed"
    assert [e.data["reason"] for e in events] == ["settings_changed"]
    assert _reserve_writes() == [80] and coordinator.reserve_by_dispatch is None
    assert "changed to 50% elsewhere" in caplog.text


async def test_a_late_reading_through_the_cloud_doesnt_end_it(hass: HomeAssistant, fake_powerwall) -> None:
    """2.12.0: the reserve written through Tesla's cloud (the local write
    failed) shows up late. Readings of the value from before don't end the
    session for DISPATCH_FALLBACK_STALE_SECONDS; another value still does."""
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    session = entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    pw.set_reserve = lambda *_a, **_k: None  # every local write fails
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch("custom_components.tesla_tedapi.dispatch.DISPATCH_FALLBACK_SETTLE_SECONDS", 0):
        await _charge_to(hass, 80)
        assert cloud(fake_powerwall).writes[-1] == ("reserve", 80)
        assert session.state is not None and session.state.fallback_cloud
        await _refresh(hass, entry)  # the gateway still reads 20
        await hass.async_block_till_done(wait_background_tasks=True)
        assert session.state is not None
        with patch("custom_components.tesla_tedapi.dispatch.DISPATCH_FALLBACK_STALE_SECONDS", 0):
            await _refresh(hass, entry)  # still 20 long after: someone set it back
            await hass.async_block_till_done(wait_background_tasks=True)
    assert session.state is None and session.last_end_reason == "settings_changed"


async def test_a_reading_from_the_cloud_can_be_late_too(hass: HomeAssistant, fake_powerwall) -> None:
    """A local write read back through the cloud (the gateway didn't give
    the setting): the old value is late, not a change. A local reading of a
    local write stays strict."""
    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch("custom_components.tesla_tedapi.dispatch.DISPATCH_FALLBACK_SETTLE_SECONDS", 0):
        await _charge_to(hass, 80)
    state = session.state
    assert state is not None and not state.fallback_cloud and state.fallback_stale == {20}
    coordinator.data = {**coordinator.data, "reserve": None}  # no reading: nothing to compare
    assert session._fallback_kept(state)
    coordinator.data = {**coordinator.data, "reserve": 20, "control_source": "cloud"}
    assert session._fallback_kept(state)
    coordinator.data = {**coordinator.data, "control_source": "mixed"}
    assert session._fallback_kept(state)
    coordinator.data = {**coordinator.data, "control_source": "local"}
    with patch("custom_components.tesla_tedapi.dispatch.DISPATCH_FALLBACK_SETTLE_SECONDS", 0):
        assert not session._fallback_kept(state)


async def test_the_users_own_reserve_write_takes_over(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator = entry.runtime_data.coordinator
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass, 80)
        await coordinator.async_set_reserve(60)  # the number entity
        assert coordinator.reserve_by_dispatch is None
        await _resume(hass)
    assert _reserve_writes() == [80, 60]  # nothing put back: the user's setting stands


async def test_accepted_commands_again_put_the_reserve_back(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass, 80)
    # A firmware that takes the command again: a real dispatch replaces the
    # fallback session, and the reserve goes back.
    await hass.services.async_call(DOMAIN, "dispatch_battery_power",
                                   {"power_watts": -2000, "duration_seconds": 600}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert session.state is not None and session.state.fallback is None
    assert _reserve_writes() == [80, 20] and coordinator.reserve_by_dispatch is None
    assert pw.dispatches[-1][0] == -2000


async def test_unloading_puts_the_reserve_back(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R, ON)
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass, 80)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _reserve_writes() == [80, 20]
    assert pw.resumes == 0


async def test_a_saved_reserve_is_put_back_after_a_restart(hass: HomeAssistant, fake_powerwall,
                                                           hass_storage, caplog) -> None:
    """Home Assistant stopped mid-session (no unload): the saved value is
    written back on the first reading after the restart."""
    entry = await _setup(hass, V1R, ON)
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass, 80)
        await entry.runtime_data.coordinator.async_save_state()
        # A crash: the session object is dropped without putting the reserve back.
        entry.runtime_data.dispatch.state = None
        entry.runtime_data.dispatch._cancel_timers()  # noqa: SLF001
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["reserve_by_dispatch"] == 20
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = entry.runtime_data.coordinator
    await _refresh(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _reserve_writes()[-1] == 20 and coordinator.reserve_by_dispatch is None
    assert "Backup reserve put back to 20%" in caplog.text


async def test_a_reserve_already_at_the_target_has_nothing_to_put_back(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    pw.settings["reserve"] = 80  # the user's own setting
    await _refresh(hass, entry)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        response = await _charge_to(hass, 80)
        assert response["fallback"] == "reserve" and session.state is not None
        assert _reserve_writes() == [] and coordinator.reserve_by_dispatch is None
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _reserve_writes() == []


async def test_a_failed_restore_is_tried_again(hass: HomeAssistant, fake_powerwall, caplog) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch("custom_components.tesla_tedapi.dispatch.DISPATCH_GRID_RETRY_SECONDS", 0):
        await _charge_to(hass, 80)
        await session._async_restore_reserve()  # noqa: SLF001  # a running session keeps it
        assert _reserve_writes() == [80]
        with patch.object(pw, "set_reserve", side_effect=OSError("gateway dropped the connection")):
            await _resume(hass)
        assert "Could not put the backup reserve back to 20%" in caplog.text
        assert session.state is None and coordinator.reserve_by_dispatch == 20
        # The next reading tries again.
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _reserve_writes() == [80, 20] and coordinator.reserve_by_dispatch is None


async def test_without_a_reserve_reading_or_with_a_failed_write(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R, ON)
    coordinator = entry.runtime_data.coordinator
    pw = local(fake_powerwall)
    with patch.object(pw, "dispatch_battery_power", side_effect=NOT_GRANTED):
        with patch.object(pw, "set_reserve", side_effect=OSError("gateway dropped the connection")), \
                pytest.raises(HomeAssistantError) as err:
            await _charge_to(hass, 80)
        assert err.value.translation_key == "dispatch_fallback_failed"
        assert coordinator.reserve_by_dispatch is None and entry.runtime_data.dispatch.state is None
        coordinator.data["reserve"] = None
        with pytest.raises(HomeAssistantError) as err:
            await _charge_to(hass, 80)
        assert err.value.translation_key == "dispatch_fallback_no_reserve"
    assert _reserve_writes() == []


async def _held_reserve_session(hass: HomeAssistant):
    """A charge_to through the reserve (20 -> 80), and a gate that holds the
    next reserve write on its way."""
    import asyncio

    entry = await _setup(hass, V1R, ON)
    coordinator, session = entry.runtime_data.coordinator, entry.runtime_data.dispatch
    writes: list[int] = []
    gate: list[asyncio.Event] = []

    async def refused(power, seconds):
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="battery_commands_not_granted")

    async def set_reserve(value, *, by_dispatch=False):
        if gate:
            await gate[0].wait()
        writes.append(int(value))
        coordinator.data["reserve"] = int(value)

    coordinator.async_send_dispatch = refused
    coordinator.async_set_reserve = set_reserve
    return coordinator, session, writes, gate


async def test_extension_as_the_old_fallback_session_expires(hass: HomeAssistant, fake_powerwall) -> None:
    """The old session's time is up while its replacement writes the reserve:
    no 'completed' end for a session that goes on, and the reserve stays."""
    import asyncio

    from homeassistant.util import dt as dt_util

    coordinator, session, writes, gate = await _held_reserve_session(hass)
    events = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    await session.async_start(-3000, 60, None, 80, target=True)
    old = session.state
    assert old is not None and old.fallback and writes == [80] and coordinator.reserve_by_dispatch == 20
    gate.append(asyncio.Event())
    new = hass.async_create_task(session.async_start(-3000, 3600, None, 90, target=True))
    for _ in range(5):
        await asyncio.sleep(0)                      # the new reserve write is on its way
    expiry = hass.async_create_task(session._async_at_end(old, dt_util.utcnow()))
    for _ in range(5):
        await asyncio.sleep(0)
    gate[0].set()
    await asyncio.gather(new, expiry)
    await hass.async_block_till_done()
    assert writes == [80, 90]
    assert session.state is not None and session.state.fallback and session.state is not old
    assert coordinator.reserve_by_dispatch == 20    # still the value to put back
    assert events == []


async def test_stop_while_the_fallback_writes_the_reserve(hass: HomeAssistant, fake_powerwall) -> None:
    """A stop during the start's reserve write: no session afterwards, and the
    reserve goes back."""
    import asyncio

    coordinator, session, writes, gate = await _held_reserve_session(hass)
    gate.append(asyncio.Event())
    start = hass.async_create_task(session.async_start(-3000, 3600, None, 80, target=True))
    for _ in range(5):
        await asyncio.sleep(0)
    stop = hass.async_create_task(session.async_stop())
    for _ in range(5):
        await asyncio.sleep(0)
    gate[0].set()
    response, _ = await asyncio.gather(start, stop)
    await hass.async_block_till_done()
    assert session.state is None and response["active"] is False
    assert writes == [80, 20]
    assert coordinator.reserve_by_dispatch is None
