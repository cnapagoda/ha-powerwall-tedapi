"""Load programs: the programs of the site's controllable devices (Backup
Switch, smart breakers) as a diagnostic sensor, made once a device has one.
Signed connection only; a site without any is asked once an hour."""
from __future__ import annotations

from aiopytedapi import DeviceProgram, DevicePrograms, GatewayConnectionError, NotSupportedError, ProgramBoundary
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.tesla_tedapi.const import DOMAIN
from custom_components.tesla_tedapi.diagnostics import async_get_config_entry_diagnostics
from custom_components.tesla_tedapi.extras import PROGRAMS_EMPTY_SECONDS, load_programs

from .conftest import DIN, FakeTedapi
from .test_gateway_extras import V1R, WIFI, _calls, _read_again, _setup, _state

SWITCH = "BackupSwitch-0001"
PROGRAMS = DevicePrograms(
    active=(DeviceProgram(device_id=SWITCH, priority="customer_override", contactor_state="open",
                          start=ProgramBoundary(static_condition="always"),
                          end=ProgramBoundary(timestamp=1798761600, islanding_state="on_grid"),
                          expiry=ProgramBoundary()),),
    inactive=(DeviceProgram(device_id=SWITCH, priority="default", contactor_state="closed"),))


def _entity_id(hass: HomeAssistant) -> str | None:
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DIN}_load_programs")


def test_load_programs() -> None:
    assert load_programs(PROGRAMS.to_dict()) == {
        "active": [{"device_id": SWITCH, "priority": "customer_override", "contactor_state": "open",
                    "start": {"static_condition": "always"},
                    "end": {"islanding_state": "on_grid", "time": "2027-01-01T00:00:00+00:00"}}],
        "inactive": [{"device_id": SWITCH, "priority": "default", "contactor_state": "closed"}]}
    # No device with a program, and answers that aren't one.
    for nothing in (DevicePrograms().to_dict(), None, {"active": "none", "inactive": ["junk"]}):
        assert load_programs(nothing) is None, nothing
    # A time that isn't a number of seconds is left out.
    assert load_programs({"active": [{"device_id": "x", "start": {"timestamp": True}}]})["active"] == [
        {"device_id": "x", "priority": None, "contactor_state": None}]


async def test_sensor_once_a_device_has_a_program(hass: HomeAssistant) -> None:
    # Most sites: none. No sensor, and not asked again with the next reads.
    entry = await _setup(hass, V1R)
    extras = entry.runtime_data.coordinator.extras
    assert _entity_id(hass) is None and extras.programs_supported
    await _read_again(hass, entry)
    assert len(_calls("programs", signed=True)) == 1

    # An hour later a device has programs: the sensor is made.
    FakeTedapi.programs = PROGRAMS
    extras._programs_at -= PROGRAMS_EMPTY_SECONDS
    await _read_again(hass, entry)
    entity = er.async_get(hass).async_get(_entity_id(hass))
    assert entity.entity_category is EntityCategory.DIAGNOSTIC and entity.disabled_by is None
    state = _state(hass, "sensor", "load_programs")
    assert state.state == "1"
    assert state.attributes["active"][0]["contactor_state"] == "open"
    assert state.attributes["inactive"] == [{"device_id": SWITCH, "priority": "default", "contactor_state": "closed"}]
    # The diagnostics download leaves the device out.
    text = str(await async_get_config_entry_diagnostics(hass, entry))
    assert "customer_override" in text and SWITCH not in text

    # Now read with the others; a failed read keeps the last values.
    FakeTedapi.programs = GatewayConnectionError("timed out")
    await _read_again(hass, entry)
    assert len(_calls("programs")) == 3
    assert _state(hass, "sensor", "load_programs").state == "1"
    # The programs are gone: none active, and back to once an hour.
    FakeTedapi.programs = None
    await _read_again(hass, entry)
    state = _state(hass, "sensor", "load_programs")
    assert (state.state, state.attributes["active"], state.attributes["inactive"]) == ("0", [], [])
    await _read_again(hass, entry)
    assert len(_calls("programs")) == 4


async def test_firmware_without_them_is_asked_once(hass: HomeAssistant) -> None:
    FakeTedapi.programs = NotSupportedError(12, "not implemented")
    entry = await _setup(hass, V1R)
    extras = entry.runtime_data.coordinator.extras
    assert extras.programs_supported is False and _entity_id(hass) is None
    extras._programs_at -= PROGRAMS_EMPTY_SECONDS
    await _read_again(hass, entry)
    assert len(_calls("programs")) == 1


async def test_not_over_the_gateway_wifi(hass: HomeAssistant) -> None:
    FakeTedapi.programs = PROGRAMS
    await _setup(hass, WIFI)
    assert _calls("programs") == [] and _entity_id(hass) is None
