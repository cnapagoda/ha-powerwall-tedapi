"""2.11.0 (#52): option "Battery commands through Tesla's cloud when the
firmware refuses them". Powerwall 3 firmware 27.2.0 refuses battery dispatch
and resume from a registered key, but takes the same signed command from
Tesla's cloud (device_command) while Remote Service Access is on in the
Tesla app: with the option on, a refused command is sent again through the
cloud relay, in longer chunks renewed less often."""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from aiopytedapi import GatewayRejectedError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.tesla_tedapi.const import (
    CONF_DISPATCH_CLOUD,
    CONF_DISPATCH_FALLBACK,
    DISPATCH_CLOUD_CHUNK_SECONDS,
    DISPATCH_CLOUD_RENEW_SECONDS,
    DOMAIN,
)

from .conftest import DIN, FakePowerwall, relay
from .test_dispatch_paths import NOT_GRANTED
from .test_storm import ACCOUNT, V1R, _refresh, _setup

ON = {CONF_DISPATCH_CLOUD: True}
REMOTE_OFF = GatewayRejectedError(21, "remote access disabled")


def _gateway(fake) -> FakePowerwall:
    """The local gateway (not the relay, which is a local-mode fake too)."""
    return [p for p in fake.instances if p.mode == "local" and not p.kwargs.get("relay")][-1]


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


def _issue(hass: HomeAssistant, prefix: str, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{prefix}_{entry.entry_id}")


async def _pass(hass: HomeAssistant, entry, freezer, seconds: int) -> None:
    """Let the session's ticks run for seconds (30 s each), the clock moving
    and the gateway polled, so the battery level stays fresh."""
    for _ in range(seconds // 30):
        freezer.tick(timedelta(seconds=30))
        await entry.runtime_data.coordinator.async_refresh()
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_off_by_default_the_refusal_stands(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, {**V1R, **ACCOUNT})
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED), \
            pytest.raises(HomeAssistantError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "battery_commands_not_granted"
    assert relay(fake_powerwall, commands=True) is None


async def test_refused_dispatch_goes_through_the_cloud(hass: HomeAssistant, fake_powerwall, freezer,
                                                       caplog) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    active = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_dispatch_active")
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED) as refused:
        response = await _charge_to(hass)
        assert response["response"]["via"] == "cloud"
        cloud = relay(fake_powerwall, commands=True)
        assert cloud is not None and cloud.kwargs["relay"][1] == 42  # the Owner API's site
        # The first command was sized before the cloud took over: a local chunk.
        assert cloud.dispatches == [(-3000.0, 120)]
        assert coordinator.dispatch_via_cloud
        assert hass.states.get(active).attributes["via_cloud"] is True
        # The firmware's refusal still shows (the repair), and the cloud path is logged once.
        assert _issue(hass, "battery_commands_not_granted", entry) is not None
        assert caplog.text.count("go through Tesla's cloud") == 1
        assert coordinator.command_results["dispatch_cloud"]["accepted"] == 1

        # Renewed through the cloud every DISPATCH_CLOUD_RENEW_SECONDS at most,
        # not at every 30 s tick; the first renewal comes at half the 120 s chunk.
        await _pass(hass, entry, freezer, 30)
        assert len(cloud.dispatches) == 1
        await _pass(hass, entry, freezer, 30)
        assert cloud.dispatches[-1] == (-3000.0, DISPATCH_CLOUD_CHUNK_SECONDS) and len(cloud.dispatches) == 2
        await _pass(hass, entry, freezer, DISPATCH_CLOUD_RENEW_SECONDS - 30)
        assert len(cloud.dispatches) == 2
        await _pass(hass, entry, freezer, 30)
        assert len(cloud.dispatches) == 3
        # Each renewal tried the gateway first (the firmware may allow it again).
        assert refused.call_count == 3

        # Stopping resumes through the cloud too.
        with patch.object(gateway, "resume_battery_operation", side_effect=NOT_GRANTED):
            response = await _resume(hass)
    assert response["response"]["via"] == "cloud" and cloud.resumes == 1
    assert hass.states.get(active).state == "off"
    assert coordinator.command_results["resume_cloud"]["accepted"] == 1


async def test_command_accepted_locally_again_ends_the_cloud_path(hass: HomeAssistant, fake_powerwall,
                                                                   freezer) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED):
        await _charge_to(hass)
    assert coordinator.dispatch_via_cloud and _issue(hass, "battery_commands_not_granted", entry) is not None
    # The firmware takes the next renewal (sized for the cloud, once): back to
    # local chunks at every tick from then on.
    await _pass(hass, entry, freezer, 60)
    assert not coordinator.dispatch_via_cloud
    await _pass(hass, entry, freezer, 30)
    assert gateway.dispatches[-1][1] == 120
    assert _issue(hass, "battery_commands_not_granted", entry) is None
    assert len(relay(fake_powerwall, commands=True).dispatches) == 1


async def test_remote_service_off_is_a_repair(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    gateway = _gateway(fake_powerwall)
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED):
        with patch.object(FakePowerwall, "dispatch_battery_power", side_effect=REMOTE_OFF), \
                pytest.raises(HomeAssistantError) as err:
            await _charge_to(hass)
        assert err.value.translation_key == "dispatch_cloud_remote_service"
        assert _issue(hass, "remote_service_needed", entry) is not None
        assert _issue(hass, "battery_commands_not_granted", entry) is not None  # the local refusal too
        assert not entry.runtime_data.coordinator.dispatch_via_cloud

        # Turned on in the Tesla app: the next command goes through and the repair clears.
        await _charge_to(hass)
    assert _issue(hass, "remote_service_needed", entry) is None
    await _resume(hass)


async def test_gateway_reporting_remote_service_on_clears_the_repair(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    coordinator = entry.runtime_data.coordinator
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(FakePowerwall, "dispatch_battery_power", side_effect=REMOTE_OFF), \
            pytest.raises(HomeAssistantError):
        await _charge_to(hass)
    assert _issue(hass, "remote_service_needed", entry) is not None
    FakePowerwall.remote_service = {"isEnabled": True, "expiryTime": "2027-01-13T21:44:41+10:30"}
    coordinator._remote_service_at = None  # the 5-minute read is due
    await _refresh(hass, entry)
    assert _issue(hass, "remote_service_needed", entry) is None


async def test_cloud_failure_falls_back_to_the_reserve(hass: HomeAssistant, fake_powerwall) -> None:
    """Both options on: when Tesla's cloud can't carry the command either, a
    charge still runs through the backup reserve."""
    entry = await _setup(hass, {**V1R, **ACCOUNT}, {**ON, CONF_DISPATCH_FALLBACK: True})
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(FakePowerwall, "dispatch_battery_power", side_effect=RuntimeError("cloud down")):
        response = await _charge_to(hass)
    assert response["fallback"] == "reserve" and response["response"]["fallback"] == "reserve"
    assert entry.runtime_data.coordinator.reserve_by_dispatch == 20
    await _resume(hass)


async def test_no_working_cloud_backup(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    for backend in entry.runtime_data.coordinator.backends:
        backend.failures = 10  # failing
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED), \
            pytest.raises(HomeAssistantError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "dispatch_cloud_no_backup"


async def test_remote_service_access_sensor(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    sensor = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_remote_service_access")
    assert sensor is not None
    state = hass.states.get(sensor)
    assert state.state == "off" and state.attributes["expires"] == "2026-05-31T05:57:05+00:00"
    FakePowerwall.remote_service = {"isEnabled": True, "expiryTime": "2027-01-13T21:44:41+10:30"}
    await _refresh(hass, entry)
    assert hass.states.get(sensor).state == "off"  # read every 5 minutes, not every poll
    coordinator._remote_service_at = None
    await _refresh(hass, entry)
    state = hass.states.get(sensor)
    # In UTC, whatever offset the gateway gives
    assert state.state == "on" and state.attributes["expires"] == "2027-01-13T11:14:41+00:00"


async def test_gateway_without_the_grant_has_no_sensor(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.remote_service = None
    await _setup(hass, V1R)
    assert er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_remote_service_access") is None


async def test_cloud_without_an_acknowledgement_fails(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    with patch.object(_gateway(fake_powerwall), "dispatch_battery_power", side_effect=NOT_GRANTED), \
            patch.object(FakePowerwall, "dispatch_battery_power", return_value=None), \
            pytest.raises(HomeAssistantError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "dispatch_cloud_failed"
    assert entry.runtime_data.coordinator.command_results["dispatch_cloud"]["not_accepted"] == 1


async def test_freeze_through_the_cloud_follows_readings_at_renewals(hass: HomeAssistant, fake_powerwall,
                                                                       freezer) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT}, ON)
    gateway = _gateway(fake_powerwall)
    more_solar = {**gateway.poll("/api/meters/aggregates"), "solar": {"instant_power": 5000.0, "energy_exported": 1}}
    with patch.object(gateway, "dispatch_battery_power", side_effect=NOT_GRANTED):
        response = await hass.services.async_call(
            DOMAIN, "freeze_battery", {"direction": "charge_only", "duration_seconds": 3600},
            blocking=True, return_response=True)
        await hass.async_block_till_done(wait_background_tasks=True)
        cloud = relay(fake_powerwall, commands=True)
        assert response["response"]["via"] == "cloud" and len(cloud.dispatches) == 1
        first = cloud.dispatches[0][0]
        # More solar moves the freeze's power, but through the cloud it is
        # sent at the next renewal only, not on every reading.
        with patch.object(FakePowerwall, "poll", return_value=more_solar):
            await _refresh(hass, entry)
            assert len(cloud.dispatches) == 1
            await _pass(hass, entry, freezer, 60)
        assert len(cloud.dispatches) == 2 and cloud.dispatches[-1][0] < first
    await _resume(hass)


async def test_remote_service_read_failure_keeps_the_last_value(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    sensor = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_remote_service_access")
    assert hass.states.get(sensor).state == "off"
    coordinator._remote_service_at = None
    with patch.object(FakePowerwall, "get_device_controller", side_effect=RuntimeError("no answer")):
        await _refresh(hass, entry)
    assert hass.states.get(sensor).state == "off"
