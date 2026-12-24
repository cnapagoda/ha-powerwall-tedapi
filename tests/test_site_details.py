"""Grid code: the grid connection the gateway was set up for, from its own
config (site_info), with the country, distributor and utility as attributes.
Diagnostic, off by default."""
from __future__ import annotations

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.tesla_tedapi.const import DOMAIN
from custom_components.tesla_tedapi.diagnostics import async_get_config_entry_diagnostics
from custom_components.tesla_tedapi.extras import site_details

from .conftest import DIN, FakePowerwall
from .test_gateway_extras import V1R, WIFI, _setup, _state

DETAILS = {"grid_code": "50Hz_230V_1_ASNZS4777.2:2020_AUS_A", "country": "Australia", "distributor": "Northgrid",
           "utility": "Acme Energy", "state": "Victoria", "retailer": "Acme Energy"}


def _entity(hass: HomeAssistant) -> er.RegistryEntry | None:
    registry = er.async_get(hass)
    return registry.async_get(registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_grid_code") or "")


async def test_off_by_default(hass: HomeAssistant) -> None:
    FakePowerwall.site_details = dict(DETAILS)
    await _setup(hass, V1R)
    entity = _entity(hass)
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entity.entity_category is EntityCategory.DIAGNOSTIC


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("config", [V1R, WIFI], ids=["signed", "wifi"])
async def test_values(hass: HomeAssistant, config: dict) -> None:
    FakePowerwall.site_details = dict(DETAILS)
    entry = await _setup(hass, config)
    state = _state(hass, "sensor", "grid_code")
    assert state.state == "50Hz_230V_1_ASNZS4777.2:2020_AUS_A"
    assert {key: state.attributes[key] for key in ("country", "distributor", "utility")} == {
        "country": "Australia", "distributor": "Northgrid", "utility": "Acme Energy"}
    # Only what the queue item names: no state or retailer.
    assert "retailer" not in state.attributes and "Victoria" not in str(state.attributes)
    # The diagnostics download leaves out what narrows the site down.
    text = str(await async_get_config_entry_diagnostics(hass, entry))
    assert "Northgrid" not in text and "Acme" not in text
    assert "ASNZS4777" in text

    # A gateway that has the code alone.
    FakePowerwall.site_details = {"grid_code": " 60Hz_240V_s_UL1741SA:2016 ", "country": None, "utility": ""}
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    state = _state(hass, "sensor", "grid_code")
    assert state.state == "60Hz_240V_s_UL1741SA:2016"
    assert (state.attributes["country"], state.attributes["distributor"], state.attributes["utility"]) == (
        None, None, None)


async def test_no_grid_code_no_sensor(hass: HomeAssistant) -> None:
    FakePowerwall.site_details = {"country": "Australia", "grid_code": 7}
    await _setup(hass, V1R)
    assert _entity(hass) is None


def test_site_details() -> None:
    assert site_details(None) is None
    assert site_details({"site_info": {"grid_code": "", "country": 61, "backup_reserve_percent": 24.0}}) is None
    # "*" is the gateway's placeholder for no value (a Powerwall 3 in Australia, for the utility).
    assert site_details({"site_info": {"grid_code": "50Hz_230V_1_SMC_ASNZS4777.2_2020_AUS_A", "utility": "*",
                                       "distributor": " * "}}) == {
        "grid_code": "50Hz_230V_1_SMC_ASNZS4777.2_2020_AUS_A"}
    assert site_details({"site_info": DETAILS}) == {key: DETAILS[key] for key in (
        "grid_code", "country", "distributor", "utility")}
