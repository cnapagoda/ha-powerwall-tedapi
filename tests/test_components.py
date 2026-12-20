"""Component firmware and state: Firmware updating, the firmware build of a
Powerwall 3's inverter, safety controller and batteries, and Batteries
connected (extras.py). Diagnostic entities, off by default."""
from __future__ import annotations

from aiopytedapi import GatewayConnectionError
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.tesla_tedapi.const import DOMAIN
from custom_components.tesla_tedapi.extras import (
    GatewayExtras,
    component_key,
    component_values,
    firmware_updating,
)

from .conftest import DIN, FakeTedapi, pw3_components
from .test_gateway_extras import V1R, WIFI, _calls, _read_again, _setup, _state

ENTITIES = [("binary_sensor", "firmware_updating"), ("sensor", "inverter_firmware"), ("sensor", "safety_firmware"),
            ("sensor", "battery_1_firmware"), ("sensor", "battery_2_firmware"), ("sensor", "batteries_connected")]


def _reads() -> tuple[int, int]:
    return len(_calls("device_controller")), len(_calls("components"))


async def test_off_by_default_and_read_once(hass: HomeAssistant) -> None:
    entry = await _setup(hass, V1R)
    registry = er.async_get(hass)
    for platform, key in ENTITIES:
        entity = registry.async_get(registry.async_get_entity_id(platform, DOMAIN, f"{DIN}_{key}"))
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
        assert entity.entity_category is EntityCategory.DIAGNOSTIC, key
    # The two empty battery slots have no sensor.
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_battery_3_firmware") is None
    # Read once, which made them; not again while every one is disabled.
    assert _reads() == (1, 1)
    await _read_again(hass, entry)
    assert _reads() == (1, 1)


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_values(hass: HomeAssistant) -> None:
    entry = await _setup(hass, V1R)
    assert _state(hass, "binary_sensor", "firmware_updating").state == "off"
    inverter = _state(hass, "sensor", "inverter_firmware")
    assert (inverter.state, inverter.attributes["state"]) == ("1122334455aabb", "active")
    assert _state(hass, "sensor", "safety_firmware").state == "99887766554433"
    own = _state(hass, "sensor", "battery_1_firmware")
    assert own.state == "0a1b2c3d4e5f60"
    assert {key: own.attributes[key] for key in ("state", "connection", "part_number")} == {
        "state": "active", "connection": "connected", "part_number": "1800420-11-F"}
    pack = _state(hass, "sensor", "battery_2_firmware")
    assert pack.state == "0a1b2c3d4e5f61"
    assert pack.name.endswith("Battery 2 firmware")
    assert "serial_number" not in pack.attributes and "number" not in pack.attributes
    connected = _state(hass, "sensor", "batteries_connected")
    assert connected.state == "2"
    assert {key: connected.attributes[key] for key in ("present", "expected", "state")} == {
        "present": 2, "expected": 2, "state": "active"}

    # Enabled: read again with the other extras.
    FakeTedapi.updating = True
    FakeTedapi.components["components"]["baggr"][0]["signals"][1]["value"] = 1
    FakeTedapi.components["components"]["baggr"][0]["signals"][5]["textValue"] = "DISCONNECTED"
    await _read_again(hass, entry)
    assert _reads() == (2, 2)
    assert _state(hass, "binary_sensor", "firmware_updating").state == "on"
    assert _state(hass, "sensor", "batteries_connected").state == "1"
    assert _state(hass, "sensor", "battery_2_firmware").attributes["connection"] == "disconnected"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_failed_reads_keep_the_last_values(hass: HomeAssistant) -> None:
    entry = await _setup(hass, V1R)
    # The components alone don't answer, then answer without an inverter.
    FakeTedapi.updating = True
    FakeTedapi.components_error = GatewayConnectionError("timed out")
    await _read_again(hass, entry)
    assert _state(hass, "binary_sensor", "firmware_updating").state == "on"
    assert _state(hass, "sensor", "inverter_firmware").state == "1122334455aabb"
    FakeTedapi.components_error = None
    FakeTedapi.components = {"components": {"pch": []}}
    await _read_again(hass, entry)
    assert _state(hass, "sensor", "inverter_firmware").state == "1122334455aabb"
    # Nothing answers.
    FakeTedapi.updating = False
    FakeTedapi.error = GatewayConnectionError("down")
    await _read_again(hass, entry)
    assert _state(hass, "binary_sensor", "firmware_updating").state == "on"
    assert _state(hass, "sensor", "batteries_connected").state == "2"


async def test_first_read_fails_then_read_again(hass: HomeAssistant) -> None:
    FakeTedapi.error = GatewayConnectionError("down")
    entry = await _setup(hass, V1R)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, f"{DIN}_firmware_updating") is None
    assert not entry.runtime_data.coordinator.extras.components_read
    FakeTedapi.error = None
    await _read_again(hass, entry)
    for platform, key in ENTITIES:
        assert registry.async_get_entity_id(platform, DOMAIN, f"{DIN}_{key}") is not None, key


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_one_enabled_entity_keeps_the_reads(hass: HomeAssistant) -> None:
    entry = await _setup(hass, V1R)
    registry = er.async_get(hass)
    # Enabling an entity reloads the entry half a minute later: not waited for.
    registry.async_update_entity(registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_battery_2_firmware"),
                                 disabled_by=None)
    await _read_again(hass, entry)
    assert _reads() == (2, 2)
    # An enabled entity that isn't one of these doesn't.
    registry.async_update_entity(registry.async_get_entity_id("sensor", DOMAIN, f"{DIN}_battery_2_firmware"),
                                 disabled_by=er.RegistryEntryDisabler.USER)
    await _read_again(hass, entry)
    assert _reads() == (2, 2)


async def test_gateway_that_reports_nothing(hass: HomeAssistant) -> None:
    """No update flag in the status and no inverter in the components: no
    entities, and it isn't asked again."""
    FakeTedapi.updating = None
    FakeTedapi.components = {"components": None}
    entry = await _setup(hass, V1R)
    registry = er.async_get(hass)
    for platform, key in ENTITIES:
        assert registry.async_get_entity_id(platform, DOMAIN, f"{DIN}_{key}") is None, key
    await _read_again(hass, entry)
    assert _reads() == (1, 1)


async def test_over_the_gateway_wifi(hass: HomeAssistant) -> None:
    await _setup(hass, WIFI)
    assert (len(_calls("device_controller", signed=False)), len(_calls("components", signed=False))) == (1, 1)
    assert er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DIN}_inverter_firmware") is not None


async def test_other_gateways_only_say_whether_firmware_is_updating(hass: HomeAssistant) -> None:
    """A Backup Gateway (a Powerwall 2 site, or one with Powerwall 3s behind
    it) isn't asked for components."""
    FakeTedapi.updating = True
    extras = GatewayExtras(hass, mode="wifi", host="192.168.91.1", gw_pwd="pw", rsa_key_path="",
                           din="1232100-00-E--TG0123456789AB")
    await extras.async_read(limits=False, components=True)
    assert (extras.firmware_updating, extras.components, extras.components_read) == (True, None, True)
    assert _reads() == (1, 0)
    # Without a connection to read with, nothing is asked.
    FakeTedapi.instances.clear()
    extras = GatewayExtras(hass, mode="wifi", host="192.168.91.1", gw_pwd="", rsa_key_path="", din=DIN)
    await extras.async_read(limits=False, components=True)
    assert (extras.firmware_updating, extras.components_read) == (None, False)
    assert _reads() == (0, 0)


def test_firmware_updating() -> None:
    assert firmware_updating(None) is None
    assert firmware_updating({"pw3Can": None, "esCan": {"firmwareUpdate": None}}) is None
    assert firmware_updating({"pw3Can": {"firmwareUpdate": {"isUpdating": "no"}}}) is None
    assert firmware_updating({"esCan": {"firmwareUpdate": {"isUpdating": False}}}) is False
    assert firmware_updating({"pw3Can": {"firmwareUpdate": {"isUpdating": False}},
                              "esCan": {"firmwareUpdate": {"isUpdating": True}}}) is True


def test_component_values() -> None:
    assert component_values(None) is None
    assert component_values({"components": {"pch": None}}) is None
    values = component_values(pw3_components())
    assert values["inverter"] == {"firmware": "1122334455aabb", "state": "active"}
    assert values["safety"] == {"firmware": "99887766554433"}
    assert [battery["number"] for battery in values["batteries"]] == [1, 2]
    assert values["batteries"][1] == {"number": 2, "firmware": "0a1b2c3d4e5f61", "state": "active",
                                      "connection": "connected", "part_number": "1807000-20-B"}
    assert values["connected"] == {"connected": 2, "present": 2, "expected": 2, "state": "active"}
    # An inverter alone: nothing else is made up.
    alone = component_values({"components": {"pch": [{"signals": [
        {"name": "PCH_appGitHash", "textValue": ""}, {"name": "PCH_State", "textValue": "Pch_Standby"}]}],
        "hvp": "none", "baggr": [{"signals": [{"name": "BAGGR_NumBatteriesConnected", "boolValue": True}]}]}})
    assert alone == {"inverter": {"firmware": None, "state": "standby"}, "safety": {"firmware": None},
                     "batteries": [],
                     "connected": {"connected": None, "present": None, "expected": None, "state": None}}


def test_component_key() -> None:
    for _, key in ENTITIES:
        assert component_key(key), key
    assert not component_key("firmware_version")
    assert not component_key("battery_x_firmware")
