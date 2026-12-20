"""2.12.0: discharge_to with follow_load: the battery covers what the home
uses beyond solar, up to power_watts (so it doesn't export), and the session
ends at the target level, unlike the discharge-only freeze, which holds there."""
from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.tesla_tedapi.const import DOMAIN, EVENT_DISPATCH_ENDED

from .conftest import FakePowerwall, local
from .test_dispatch_cloud import _resume
from .test_storm import V1R, _eid, _refresh, _setup


def _readings(home: float, solar: float) -> dict:
    return {"site": {"instant_power": home - solar, "energy_imported": 1_000_000, "energy_exported": 2_000_000},
            "battery": {"instant_power": 0.0, "energy_imported": 500_000, "energy_exported": 450_000},
            "solar": {"instant_power": solar, "energy_exported": 3_000_000},
            "load": {"instant_power": home, "energy_imported": 1_500_000}}


async def _discharge(hass: HomeAssistant, target: int = 40, **extra) -> dict:
    response = await hass.services.async_call(
        DOMAIN, "discharge_to", {"target_soc": target, "power_watts": 5000, "max_minutes": 60, **extra},
        blocking=True, return_response=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    return response


async def test_follows_the_home_and_ends_at_the_target(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    gateway = local(fake_powerwall)
    events = async_capture_events(hass, EVENT_DISPATCH_ENDED)
    active = _eid(hass, "binary_sensor", "dispatch_active")
    with patch.object(FakePowerwall, "poll", return_value=_readings(home=3500.0, solar=1000.0)):
        await _refresh(hass, entry)
        response = await _discharge(hass, follow_load=True)
        # What the home uses beyond solar, not the 5000 W asked for.
        assert gateway.dispatches[-1][0] == 2500.0
        assert response["freeze"] == "discharge_only" and response["max_power_watts"] == 5000.0
        assert response["target_soc"] == 40
        attrs = hass.states.get(active).attributes
        assert attrs["target_soc"] == 40 and attrs["freeze"] == "discharge_only"

    # The home uses more than the cap: the cap.
    with patch.object(FakePowerwall, "poll", return_value=_readings(home=7000.0, solar=0.0)):
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert gateway.dispatches[-1][0] == 5000.0

    # Solar covers the home: a hold, still running.
    with patch.object(FakePowerwall, "poll", return_value=_readings(home=1000.0, solar=3000.0)):
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert gateway.dispatches[-1][0] == 0.0 and hass.states.get(active).state == "on"

    # The target: it ends (a freeze would hold here) and hands the battery back.
    resumes = gateway.resumes
    FakePowerwall.soe = 42.0  # raw scale -> 38.9 on the app scale
    await _refresh(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(active).state == "off"
    assert gateway.resumes == resumes + 1
    assert events[-1].data["reason"] == "target_reached"


async def test_without_follow_load_it_is_a_fixed_power(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, V1R)
    response = await _discharge(hass)
    assert response["freeze"] is None and local(fake_powerwall).dispatches[-1][0] == 5000.0
    await _resume(hass)


async def test_the_freeze_still_holds_at_its_floor(hass: HomeAssistant, fake_powerwall) -> None:
    """A discharge-only freeze with min_soc keeps running at its floor."""
    entry = await _setup(hass, V1R)
    active = _eid(hass, "binary_sensor", "dispatch_active")
    with patch.object(FakePowerwall, "poll", return_value=_readings(home=3500.0, solar=1000.0)):
        await hass.services.async_call(
            DOMAIN, "freeze_battery", {"direction": "discharge_only", "duration_seconds": 3600, "min_soc": 40},
            blocking=True, return_response=True)
        FakePowerwall.soe = 42.0
        await _refresh(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(active).state == "on"
    assert local(fake_powerwall).dispatches[-1][0] == 0.0
    await _resume(hass)
