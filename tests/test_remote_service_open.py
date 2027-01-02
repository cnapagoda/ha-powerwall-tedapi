"""2.12.0: before a battery command goes through Tesla's cloud (option
"Battery commands through Tesla's cloud when the firmware refuses them"),
Remote Service Access is checked on the gateway. Off: the integration opens
it for 30 minutes, opens it again while commands keep going through the
cloud, and closes it when they end. A window opened in the Tesla app is
never shortened or closed."""
from __future__ import annotations

from datetime import timedelta
import logging
from unittest.mock import patch

from aiopytedapi import GatewayRejectedError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.tesla_tedapi.const import (
    CONF_DISPATCH_FALLBACK,
    DISPATCH_CLOUD_CHUNK_SECONDS,
    DOMAIN,
    REMOTE_SERVICE_OPEN_SECONDS,
)

from .conftest import DIN, FakePowerwall, relay
from .test_dispatch_cloud import ON, _charge_to, _gateway, _issue, _resume
from .test_dispatch_paths import NOT_GRANTED
from .test_storm import ACCOUNT, V1R, _refresh, _setup

USER_WINDOW = {"isEnabled": True, "expiryTime": "2027-01-13T21:44:41+10:30", "sessionId": "9"}
REFUSED = GatewayRejectedError(7, "authorized client: operation not granted")
LOGGER = "custom_components.tesla_tedapi.coordinator"


def _sensor(hass: HomeAssistant):
    return hass.states.get(er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN,
                                                                  f"{DIN}_remote_service_access"))


async def _skip(hass: HomeAssistant, entry, freezer, minutes: int) -> None:
    """_pass in 2-minute steps: the level stays fresh enough for the session,
    which renews through the cloud at every other step."""
    for _ in range(minutes // 2):
        freezer.tick(timedelta(minutes=2))
        await entry.runtime_data.coordinator.async_refresh()
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


def _warnings(caplog, text: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and text in r.getMessage()]


async def test_off_is_opened_then_closed_after_the_resume(hass: HomeAssistant, fake_powerwall, hass_storage,
                                                          caplog) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(gateway, "resume_battery_operation", side_effect=NOT_GRANTED):
        response = await _charge_to(hass)
        assert response["response"]["via"] == "cloud"
        # Opened over the signed connection for 30 minutes, before the command went.
        assert FakePowerwall.remote_service_calls == [("open", REMOTE_SERVICE_OPEN_SECONDS, False)]
        assert len(relay(fake_powerwall, commands=True).dispatches) == 1
        assert coordinator.remote_service_opened is not None
        assert coordinator.command_results["remote_service_open"]["accepted"] == 1
        assert len(_warnings(caplog, "Remote Service Access was off: opened for 30 minutes")) == 1
        await _refresh(hass, entry)
        state = _sensor(hass)
        assert state.state == "on" and state.attributes["opened_by_integration"] is True
        assert state.attributes["expires"] == coordinator.remote_service_opened

        await _resume(hass)
    # The resume went through the cloud too, then the window was closed.
    assert FakePowerwall.remote_service_calls[-1] == ("close", 0, False)
    assert len(FakePowerwall.remote_service_calls) == 2
    assert coordinator.remote_service_opened is None
    assert len(_warnings(caplog, "Remote Service Access closed again")) == 1
    await _refresh(hass, entry)
    state = _sensor(hass)
    assert state.state == "off" and state.attributes["opened_by_integration"] is False
    await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["remote_service_opened"] is None


async def test_open_refused_locally_goes_through_the_cloud(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(gateway, "open_remote_service_access", side_effect=REFUSED), \
            patch.object(gateway, "close_remote_service_access", side_effect=REFUSED):
        response = await _charge_to(hass)
        assert response["response"]["via"] == "cloud"
        assert FakePowerwall.remote_service_calls == [("open", REMOTE_SERVICE_OPEN_SECONDS, True)]
        assert coordinator.command_results["remote_service_open"]["last_not_accepted"]["code"] == 7
        assert coordinator.command_results["remote_service_open_cloud"]["accepted"] == 1
        # Closing follows the same two steps.
        await _resume(hass)
    assert FakePowerwall.remote_service_calls[-1] == ("close", 0, True)
    assert coordinator.remote_service_opened is None


async def test_not_opened_either_way_is_the_repair_and_the_reserve(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, {**ON, CONF_DISPATCH_FALLBACK: True})
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(FakePowerwall, "open_remote_service_access", side_effect=REFUSED):
        with pytest.raises(HomeAssistantError) as err:  # a discharge has no reserve fallback
            await hass.services.async_call(
                DOMAIN, "dispatch_battery_power", {"power_watts": 2000, "duration_seconds": 600},
                blocking=True, return_response=True)
        assert err.value.translation_key == "dispatch_cloud_remote_service"
        assert "couldn't be opened from here" in err.value.translation_placeholders["reason"]
        assert _issue(hass, "remote_service_needed", entry) is not None
        # Nothing was sent to Tesla's cloud as a battery command.
        assert relay(fake_powerwall, commands=True).dispatches == []
        assert coordinator.remote_service_opened is None
        assert coordinator.command_results["remote_service_open_cloud"]["not_accepted"] == 1

        response = await _charge_to(hass)
    assert response["fallback"] == "reserve"
    await _resume(hass)
    assert FakePowerwall.remote_service_calls == []


async def test_no_cloud_backup_to_open_it_through(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    gateway = _gateway(fake_powerwall)
    for backend in entry.runtime_data.coordinator.backends:
        backend.failures = 10  # failing
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(gateway, "open_remote_service_access", side_effect=REFUSED), \
            pytest.raises(HomeAssistantError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "dispatch_cloud_no_backup"


async def test_a_window_opened_in_the_tesla_app_is_left_alone(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.remote_service = dict(USER_WINDOW)
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED):
        response = await _charge_to(hass)
    assert response["response"]["via"] == "cloud"
    await _resume(hass)
    assert FakePowerwall.remote_service_calls == []
    assert entry.runtime_data.coordinator.remote_service_opened is None
    await _refresh(hass, entry)
    state = _sensor(hass)
    assert state.state == "on" and state.attributes["opened_by_integration"] is False


@pytest.mark.parametrize("grant", [
    None,                                                # the gateway doesn't report it
    {"expiryTime": "2026-05-31T05:57:05Z"},              # nor whether it's on
    {"isEnabled": True},                                 # on, until an unknown time
])
async def test_when_the_gateway_cannot_say_the_command_is_sent(hass: HomeAssistant, fake_powerwall, grant) -> None:
    FakePowerwall.remote_service = grant
    await _setup(hass, {**V1R, **ACCOUNT}, ON)
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        response = await _charge_to(hass)
    assert response["response"]["via"] == "cloud"
    await _resume(hass)
    assert FakePowerwall.remote_service_calls == []


async def test_a_failed_read_sends_the_command(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    entry.runtime_data.coordinator._remote_service_at = None  # no recent answer
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(FakePowerwall, "get_device_controller", side_effect=RuntimeError("no answer")):
        response = await _charge_to(hass)
    assert response["response"]["via"] == "cloud"
    assert FakePowerwall.remote_service_calls == []
    await _resume(hass)


async def test_an_ended_window_is_opened(hass: HomeAssistant, fake_powerwall) -> None:
    """The gateway still says "on" for a window whose time has passed."""
    FakePowerwall.remote_service = {"isEnabled": True, "expiryTime": "2026-05-31T05:57:05Z"}
    await _setup(hass, {**V1R, **ACCOUNT}, ON)
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass)
    assert FakePowerwall.remote_service_calls == [("open", REMOTE_SERVICE_OPEN_SECONDS, False)]
    await _resume(hass)


async def test_own_window_is_opened_again_before_it_ends(hass: HomeAssistant, fake_powerwall, freezer,
                                                         caplog) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass, minutes=60)
        first = coordinator.remote_service_opened
        # Renewals for 24 minutes: the window still has more than 5 minutes.
        await _skip(hass, entry, freezer, 24)
        assert FakePowerwall.remote_service_calls == [("open", REMOTE_SERVICE_OPEN_SECONDS, False)]
        assert coordinator.remote_service_opened == first
        # Less than 5 minutes left at a renewal: opened for another 30 minutes.
        await _skip(hass, entry, freezer, 4)
        assert FakePowerwall.remote_service_calls == [("open", REMOTE_SERVICE_OPEN_SECONDS, False)] * 2
        assert coordinator.remote_service_opened > first
        assert _warnings(caplog, "opened again")[0].levelno == logging.INFO
        assert _sensor(hass).attributes["opened_by_integration"] is True
        await _resume(hass)
    assert FakePowerwall.remote_service_calls[-1][0] == "close"


async def test_window_taken_over_in_the_tesla_app_is_not_closed(hass: HomeAssistant, fake_powerwall,
                                                                freezer) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass)
        assert coordinator.remote_service_opened is not None
        # The user turns it on in the Tesla app: it now ends at another time.
        FakePowerwall.remote_service = dict(USER_WINDOW)
        coordinator._remote_service_at = None  # the last answer is over a minute old
        await _skip(hass, entry, freezer, 4)  # a renewal reads it again
        assert coordinator.remote_service_opened is None
        await _resume(hass)
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open"]
    assert FakePowerwall.remote_service == USER_WINDOW


async def test_taken_over_just_before_the_resume(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass)
    FakePowerwall.remote_service = dict(USER_WINDOW)
    await _resume(hass)  # accepted locally; the close reads the gateway first
    assert coordinator.remote_service_opened is None
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open"]


async def test_closed_once_no_cloud_command_runs_any_more(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """A session that fell back to the reserve sends no resume: the window is
    closed once the last cloud command has run out."""
    entry = await _setup(hass, {**V1R, **ACCOUNT}, {**ON, CONF_DISPATCH_FALLBACK: True})
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(FakePowerwall, "dispatch_battery_power", side_effect=RuntimeError("cloud down")):
        response = await _charge_to(hass)
        assert response["fallback"] == "reserve" and coordinator.remote_service_opened is not None
        await _resume(hass)
    assert coordinator.remote_service_opened is not None  # the reserve went back; nothing was resumed
    for _ in range(DISPATCH_CLOUD_CHUNK_SECONDS // 30):
        freezer.tick(timedelta(seconds=30))
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open"]
    freezer.tick(timedelta(seconds=30))
    await _refresh(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open", "close"]
    assert coordinator.remote_service_opened is None


async def test_close_that_fails_is_left_to_end_by_itself(hass: HomeAssistant, fake_powerwall, freezer,
                                                         caplog) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass)
    with patch.object(FakePowerwall, "close_remote_service_access", side_effect=REFUSED) as close:
        await _resume(hass)
        assert close.call_count == 2  # the signed connection, then Tesla's cloud
        assert coordinator.remote_service_opened is not None
        assert len(_warnings(caplog, "couldn't be closed")) == 1
        # Not tried at every reading from then on.
        freezer.tick(timedelta(seconds=DISPATCH_CLOUD_CHUNK_SECONDS + 30))
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert close.call_count == 2
        # Once its time has passed it isn't ours to track any more.
        freezer.tick(timedelta(seconds=REMOTE_SERVICE_OPEN_SECONDS))
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.remote_service_opened is None


async def test_close_waits_for_a_reading_of_whose_window_it_is(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass)
    with patch.object(FakePowerwall, "get_device_controller", side_effect=RuntimeError("no answer")):
        await _resume(hass)
    assert coordinator.remote_service_opened is not None
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open"]
    await coordinator.async_close_remote_service()
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open", "close"]


def _entry(hass: HomeAssistant, hass_storage, opened: str | None) -> MockConfigEntry:
    """An entry whose store says a window was opened before the restart."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data={**V1R, **ACCOUNT}, minor_version=2,
                            options=ON, title="Powerwall", entry_id="restarted")
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {"version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
                                                  "data": {"remote_service_opened": opened}}
    entry.add_to_hass(hass)
    return entry


async def test_own_window_is_closed_after_a_restart(hass: HomeAssistant, fake_powerwall, hass_storage) -> None:
    ends = dt_util.utcnow().replace(microsecond=0) + timedelta(minutes=20)
    FakePowerwall.remote_service = {"isEnabled": True, "expiryTime": ends.isoformat(), "sessionId": "2"}
    entry = _entry(hass, hass_storage, ends.isoformat())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # No dispatch survives a restart, so the window left open is closed.
    assert FakePowerwall.remote_service_calls == [("close", 0, False)]
    assert entry.runtime_data.coordinator.remote_service_opened is None


@pytest.mark.parametrize(("opened", "grant"), [
    # Opened again in the Tesla app while Home Assistant was down.
    ((dt_util.utcnow() + timedelta(minutes=20)).isoformat(), USER_WINDOW),
    # Ended while Home Assistant was down.
    ("2026-05-31T05:57:05+00:00", {"isEnabled": False, "expiryTime": "2026-05-31T05:57:05Z"}),
    # Not a time: nothing to track.
    ("soon", USER_WINDOW),
])
async def test_after_a_restart_other_windows_are_left_alone(hass: HomeAssistant, fake_powerwall, hass_storage,
                                                            opened, grant) -> None:
    FakePowerwall.remote_service = dict(grant)
    entry = _entry(hass, hass_storage, opened)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert FakePowerwall.remote_service_calls == []
    assert entry.runtime_data.coordinator.remote_service_opened is None
    assert FakePowerwall.remote_service == grant


async def test_close_leaves_a_window_a_new_dispatch_is_using(hass: HomeAssistant, fake_powerwall) -> None:
    """A close asked for after a resume, overtaken by a new dispatch through
    the cloud: the window stays open for it (closing it made the next command
    fail with the "turn on Remote Service Access" repair)."""
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(gateway, "resume_battery_operation", side_effect=NOT_GRANTED):
        await _charge_to(hass)
        assert coordinator._cloud_dispatch_at is not None and coordinator.remote_service_opened is not None
        await coordinator.async_close_remote_service()      # the earlier resume's close, arriving late
        assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open"]
        assert coordinator.remote_service_opened is not None
        assert _issue(hass, "remote_service_needed", entry) is None
        # The commands and the close take turns.
        assert not coordinator._remote_service_lock.locked()
        await _resume(hass)
    assert coordinator._cloud_dispatch_at is None
    assert [call[0] for call in FakePowerwall.remote_service_calls] == ["open", "close"]
    assert coordinator.remote_service_opened is None
