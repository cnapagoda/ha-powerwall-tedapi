"""The gateway's own health flags as binary sensors: Grid OK, Microgrid OK,
Grid contactor closed, Site running and Site manager running. Diagnostic,
off by default, from the status of each full reading."""
from __future__ import annotations

from aiopytedapi import GatewayConnectionError
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.tesla_tedapi.const import DOMAIN
from custom_components.tesla_tedapi.extras import SITE_HEALTH_KEYS, site_health

from .conftest import DIN, FakePowerwall, gateway_status
from .test_gateway_extras import V1R, WIFI, _setup, _state


async def _refresh(hass: HomeAssistant, entry) -> None:
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()


def _made(hass: HomeAssistant) -> list[str]:
    registry = er.async_get(hass)
    return [key for key in SITE_HEALTH_KEYS if registry.async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_{key}")]


async def test_off_by_default(hass: HomeAssistant) -> None:
    await _setup(hass, V1R)
    registry = er.async_get(hass)
    assert _made(hass) == list(SITE_HEALTH_KEYS)
    for key in SITE_HEALTH_KEYS:
        entity = registry.async_get(registry.async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_{key}"))
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
        assert entity.entity_category is EntityCategory.DIAGNOSTIC, key


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("config", [V1R, WIFI], ids=["signed", "wifi"])
async def test_values(hass: HomeAssistant, config: dict) -> None:
    entry = await _setup(hass, config)
    assert {key: _state(hass, "binary_sensor", key).state for key in SITE_HEALTH_KEYS} == dict.fromkeys(
        SITE_HEALTH_KEYS, "on")
    assert _state(hass, "binary_sensor", "grid_contactor_closed").attributes["island_mode"] == "backup"
    assert _state(hass, "binary_sensor", "site_running").attributes["shutdown_reasons"] == []
    assert _state(hass, "binary_sensor", "site_running").attributes["device_class"] == "running"
    assert "shutdown_reasons" not in _state(hass, "binary_sensor", "grid_ok").attributes

    # Off the grid on purpose while the grid is there, then a shutdown.
    FakePowerwall.status_answer["control"]["islanding"].update(contactorClosed=False, customerIslandMode="ISLAND")
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor", "grid_contactor_closed").state == "off"
    assert _state(hass, "binary_sensor", "grid_contactor_closed").attributes["island_mode"] == "island"
    assert _state(hass, "binary_sensor", "grid_ok").state == "on"
    FakePowerwall.status_answer["control"]["islanding"].update(gridOK=False, microGridOK=False)
    FakePowerwall.status_answer["control"]["siteShutdown"] = {"isShutDown": True, "reasons": ["WaitForUser"]}
    FakePowerwall.status_answer["system"]["sitemanagerStatus"]["isRunning"] = False
    await _refresh(hass, entry)
    assert {key: _state(hass, "binary_sensor", key).state for key in SITE_HEALTH_KEYS} == dict.fromkeys(
        SITE_HEALTH_KEYS, "off")
    assert _state(hass, "binary_sensor", "site_running").attributes["shutdown_reasons"] == ["WaitForUser"]


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_status_without_the_flags(hass: HomeAssistant) -> None:
    """Only the flags the status has get an entity; one that stops coming
    shows unavailable, as does every one when the status can't be read."""
    FakePowerwall.status_answer = {"control": {"islanding": {"gridOK": True, "contactorClosed": None}}}
    entry = await _setup(hass, V1R)
    assert _made(hass) == ["grid_ok"]
    FakePowerwall.status_answer = gateway_status()
    await _refresh(hass, entry)
    assert _made(hass) == list(SITE_HEALTH_KEYS)
    del FakePowerwall.status_answer["control"]["islanding"]["microGridOK"]
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor", "microgrid_ok").state == "unavailable"
    assert _state(hass, "binary_sensor", "grid_ok").state == "on"
    FakePowerwall.status_answer = GatewayConnectionError("timed out")
    await _refresh(hass, entry)
    assert _state(hass, "binary_sensor", "grid_ok").state == "unavailable"
    assert _state(hass, "sensor", "battery_level").state != "unavailable"


async def test_no_status_no_entities(hass: HomeAssistant) -> None:
    FakePowerwall.status_answer = None
    await _setup(hass, V1R)
    assert _made(hass) == []


def test_site_health() -> None:
    assert site_health(None) is None
    assert site_health({"control": {"islanding": {"gridOK": "yes"}, "siteShutdown": None}, "system": []}) is None
    assert site_health(gateway_status()) == {
        "grid_ok": True, "microgrid_ok": True, "grid_contactor_closed": True, "site_running": True,
        "site_manager_running": True, "island_mode": "backup", "shutdown_reasons": []}
    assert site_health({"control": {"siteShutdown": {"isShutDown": True, "reasons": "none"}}}) == {
        "grid_ok": None, "microgrid_ok": None, "grid_contactor_closed": None, "site_running": False,
        "site_manager_running": None, "island_mode": None, "shutdown_reasons": []}
