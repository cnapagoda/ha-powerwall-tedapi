"""Home frequency (the home side of the gateway), Grid frequency from the
gateway where the inverter reports none, and the state of each solar input
as a sensor. Diagnostic, the new ones off by default."""
from __future__ import annotations

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.tesla_tedapi import phases
from custom_components.tesla_tedapi.sensor import STRING_KINDS, _input_state, _string_sensors

from .conftest import DIN, FakePowerwall
from .test_storm import V1R, _eid, _refresh, _setup

# A sync board's readings: single phase, the grid at 49.97 Hz.
SYNC = {f"TESYNC--{DIN}": {
    "ISLAND_FreqL1_Main": 49.974, "ISLAND_FreqL2_Main": 0.0, "ISLAND_FreqL3_Main": None,
    "ISLAND_FreqL1_Load": 49.981, "ISLAND_FreqL2_Load": 0, "ISLAND_FreqL3_Load": True}}


def test_frequency_of_a_side() -> None:
    assert (phases.frequency(SYNC, "grid"), phases.frequency(SYNC, "home")) == (49.97, 49.98)
    # The first phase with one: L1 isn't wired here.
    assert phases.frequency({"a": {"ISLAND_FreqL1_Load": 0.0, "ISLAND_FreqL2_Load": 60.02}}, "home") == 60.02
    # An outage: nothing on the grid side, the Powerwall's own on the home side.
    outage = {"a": {"ISLAND_FreqL1_Main": 0.0, "ISLAND_FreqL2_Main": 0, "ISLAND_FreqL1_Load": 52.5}}
    assert (phases.frequency(outage, "grid"), phases.frequency(outage, "home")) == (0.0, 52.5)
    # A Powerwall 3 without a sync board: the block is there, its signals aren't.
    assert phases.frequency({"TESYNC--None--None": {"ISLAND_FreqL1_Load": None}, "other": "junk"}, "home") is None
    assert phases.frequency(None, "grid") is None


def test_input_state() -> None:
    assert _input_state("Pv_Active") == _input_state("PV_Active") == "active"
    assert _input_state("Pv_Active_Parallel") == "active_parallel"
    assert _input_state(" Pv_Standby ") == "standby"
    assert _input_state("PV_Disabled") == "disabled"
    # The library's word for an input without a state, and no state at all.
    for nothing in ("Unknown", "", "Pv_", None, 3):
        assert _input_state(nothing) is None, nothing
    assert _string_sensors("2A")[-1].key == "string_2A_state" and "state" in STRING_KINDS


async def test_off_by_default(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.extra_packs = SYNC
    await _setup(hass, V1R)
    registry = er.async_get(hass)
    for key in ("home_frequency", "string_A_state"):
        entity = registry.async_get(_eid(hass, "sensor", key))
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
        assert entity.entity_category is EntityCategory.DIAGNOSTIC, key
    # Only inputs in use, like their other sensors.
    assert _eid(hass, "sensor", "string_B_state") is None
    # Grid frequency stays the inverter's.
    assert hass.states.get(_eid(hass, "sensor", "grid_frequency")).state == "50.01"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_values(hass: HomeAssistant, fake_powerwall, monkeypatch: pytest.MonkeyPatch) -> None:
    FakePowerwall.extra_packs = SYNC
    entry = await _setup(hass, V1R)
    home = hass.states.get(_eid(hass, "sensor", "home_frequency"))
    assert (home.state, home.attributes["unit_of_measurement"], home.attributes["device_class"]) == (
        "49.98", "Hz", "frequency")
    state = hass.states.get(_eid(hass, "sensor", "string_A_state"))
    assert state.state == "active" and state.name.endswith("Solar input A state")
    # The power sensor keeps the gateway's own word as its attribute.
    assert hass.states.get(_eid(hass, "sensor", "string_A_power")).attributes["state"] == "PV_Active"

    # An inverter that reports no frequency: the gateway's grid side shows.
    vitals = FakePowerwall.vitals

    def without_inverter_frequency(self: FakePowerwall) -> dict:
        found = vitals(self)
        block = found[f"TEPINV--{DIN}"]
        block.pop("PINV_Fout")
        found[f"PVAC--{DIN}"]["PVAC_PvState_A"] = "Pv_Standby"
        return found

    monkeypatch.setattr(FakePowerwall, "vitals", without_inverter_frequency)
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "grid_frequency")).state == "49.97"
    assert hass.states.get(_eid(hass, "sensor", "string_A_state")).state == "standby"


async def test_no_home_frequency_without_the_signal(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    assert entry.runtime_data.coordinator.data["home_frequency"] is None
    assert _eid(hass, "sensor", "home_frequency") is None
