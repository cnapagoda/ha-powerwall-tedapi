"""2.4.0: the recommended blueprints load as automations and call the
integration's actions (mocked) as intended."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
import shutil

from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint import models
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.tesla_tedapi.const import DOMAIN

SOURCE = Path(__file__).parent.parent / "blueprints" / "automation" / "tesla_tedapi"
BLUEPRINTS = sorted(p.name for p in SOURCE.glob("*.yaml"))
PRICE, FEED_IN = "sensor.import_price", "sensor.feed_in_price"
EXPORT, MODE, DISPATCH, LEVEL = ("select.powerwall_grid_export", "select.powerwall_operation_mode",
                                 "binary_sensor.powerwall_dispatch_active", "sensor.powerwall_battery_level")
GRID, GRID_POWER, PROBLEM, RESERVE = ("binary_sensor.powerwall_grid_connected", "sensor.powerwall_grid_power",
                                      "binary_sensor.powerwall_problem", "number.powerwall_backup_reserve")
PUMP, HEATER, WARNING = "input_boolean.pump", "input_boolean.heater", "binary_sensor.storm_warning"


@pytest.fixture
async def blueprint_dir(hass: HomeAssistant, tmp_path):
    hass.config.config_dir = str(tmp_path)
    shutil.copytree(SOURCE, tmp_path / "blueprints" / "automation" / "tesla_tedapi")
    hass.states.async_set(MODE, "self_consumption")
    hass.states.async_set(DISPATCH, "off")
    hass.states.async_set(LEVEL, "55")
    return tmp_path


async def _automation(hass: HomeAssistant, name: str, inputs: dict) -> None:
    assert await async_setup_component(hass, "automation", {"automation": {
        "alias": name, "use_blueprint": {"path": f"tesla_tedapi/{name}", "input": inputs}}})
    await hass.async_block_till_done()


def _calls(hass: HomeAssistant, domain: str, *services: str) -> dict:
    return {s: async_mock_service(hass, domain, s) for s in services}


@pytest.mark.parametrize("name", BLUEPRINTS)
def test_blueprint_is_valid(name: str) -> None:
    data = load_yaml(SOURCE / name)
    blueprint = models.Blueprint(data, expected_domain="automation", schema=AUTOMATION_BLUEPRINT_SCHEMA)
    assert blueprint.metadata["source_url"].endswith(f"blueprints/automation/tesla_tedapi/{name}")
    text = (SOURCE / name).read_text()
    if "charge_to" in text or "discharge_to" in text:
        assert "warranty" in blueprint.metadata["description"]


async def test_negative_feed_in(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "select", "select_option")
    hass.states.async_set(EXPORT, "battery_ok")
    hass.states.async_set(FEED_IN, "0.05")
    await _automation(hass, "negative_feed_in.yaml", {
        "feed_in_price": FEED_IN, "export_select": EXPORT, "threshold": 0, "minutes": 5,
        "restore": "pv_only"})

    hass.states.async_set(FEED_IN, "-0.02")
    await hass.async_block_till_done()
    assert calls["select_option"] == []  # not before 5 minutes
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()
    assert [c.data["option"] for c in calls["select_option"]] == ["never"]

    hass.states.async_set(EXPORT, "never")
    hass.states.async_set(FEED_IN, "0.03")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=12))
    await hass.async_block_till_done()
    assert [c.data["option"] for c in calls["select_option"]] == ["never", "pv_only"]


async def test_negative_feed_in_last_resort_off_grid(hass: HomeAssistant, blueprint_dir) -> None:
    """2.9.0: still exporting with export never: off-grid for curtailment, and
    back on the grid (only that run) when the price recovers."""
    calls = {**_calls(hass, "select", "select_option"), **_calls(hass, DOMAIN, "go_off_grid", "reconnect_grid")}
    hass.states.async_set(EXPORT, "never")
    hass.states.async_set(FEED_IN, "-0.05")
    hass.states.async_set(GRID_POWER, "0")
    await _automation(hass, "negative_feed_in.yaml", {
        "feed_in_price": FEED_IN, "export_select": EXPORT, "off_grid": True, "grid_power": GRID_POWER,
        "export_watts": 200, "off_grid_minutes": 10, "min_soc": 45, "daily_limit": 120})

    hass.states.async_set(GRID_POWER, "-1500")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    assert len(calls["go_off_grid"]) == 1
    data = dict(calls["go_off_grid"][0].data)
    assert data.pop("config_entry_id", None) is None  # a state without a registry entry here
    assert data == {"confirm": True, "curtailment": True, "min_soc": 45, "daily_limit_minutes": 120}

    hass.states.async_set(GRID_POWER, "0")
    hass.states.async_set(FEED_IN, "0.03")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=17))
    await hass.async_block_till_done()
    assert [c.data["curtailment_only"] for c in calls["reconnect_grid"]] == [True]
    assert [c.data["option"] for c in calls["select_option"]] == ["battery_ok"]


async def test_negative_feed_in_off_grid_needs_the_option_and_a_low_price(hass: HomeAssistant,
                                                                         blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "go_off_grid", "reconnect_grid")
    hass.states.async_set(EXPORT, "never")
    hass.states.async_set(FEED_IN, "-0.05")
    hass.states.async_set(GRID_POWER, "0")
    # Off by default: exporting changes nothing, nor does the price recovering.
    await _automation(hass, "negative_feed_in.yaml", {
        "feed_in_price": FEED_IN, "export_select": EXPORT, "grid_power": GRID_POWER})
    hass.states.async_set(GRID_POWER, "-1500")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    hass.states.async_set(FEED_IN, "0.03")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=17))
    await hass.async_block_till_done()
    assert calls["go_off_grid"] == [] and calls["reconnect_grid"] == []


async def test_negative_feed_in_off_grid_only_below_the_price(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "go_off_grid")
    hass.states.async_set(EXPORT, "never")  # e.g. set by hand
    hass.states.async_set(FEED_IN, "0.05")
    hass.states.async_set(GRID_POWER, "0")
    await _automation(hass, "negative_feed_in.yaml", {
        "feed_in_price": FEED_IN, "export_select": EXPORT, "off_grid": True, "grid_power": GRID_POWER})
    hass.states.async_set(GRID_POWER, "-1500")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    assert calls["go_off_grid"] == []


async def test_negative_feed_in_leaves_never_alone(hass: HomeAssistant, blueprint_dir) -> None:
    """Export already never: nothing to change when the price goes negative."""
    calls = _calls(hass, "select", "select_option")
    hass.states.async_set(EXPORT, "never")
    hass.states.async_set(FEED_IN, "0.05")
    await _automation(hass, "negative_feed_in.yaml", {"feed_in_price": FEED_IN, "export_select": EXPORT})
    hass.states.async_set(FEED_IN, "-0.02")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done()
    assert calls["select_option"] == []  # already never


async def test_cheap_import_charge(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "charge_to", "resume_battery_operation")
    hass.states.async_set(PRICE, "0.20")
    await _automation(hass, "cheap_import_charge.yaml", {
        "powerwall": "entry1", "import_price": PRICE, "threshold": 0.05, "target_soc": 80,
        "power": 4000, "max_minutes": 90, "dispatch_active": DISPATCH, "operation_mode": MODE})

    hass.states.async_set(PRICE, "-0.01")
    await hass.async_block_till_done()
    assert [c.data for c in calls["charge_to"]] == [
        {"config_entry_id": "entry1", "target_soc": 80, "power_watts": 4000, "max_minutes": 90}]

    hass.states.async_set(DISPATCH, "on", {"power_watts": -4000})
    hass.states.async_set(PRICE, "0.30")
    await hass.async_block_till_done()
    assert len(calls["resume_battery_operation"]) == 1

    # Autonomous (Tesla's time-based control): left alone.
    hass.states.async_set(MODE, "autonomous")
    hass.states.async_set(PRICE, "0.01")
    await hass.async_block_till_done()
    assert len(calls["charge_to"]) == 1


async def test_cheap_import_does_not_stop_a_discharge(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "charge_to", "resume_battery_operation")
    hass.states.async_set(PRICE, "0.01")
    await _automation(hass, "cheap_import_charge.yaml", {
        "powerwall": "entry1", "import_price": PRICE, "dispatch_active": DISPATCH, "operation_mode": MODE})
    hass.states.async_set(DISPATCH, "on", {"power_watts": 3000})
    hass.states.async_set(PRICE, "0.40")
    await hass.async_block_till_done()
    assert calls["resume_battery_operation"] == []


async def test_price_spike_discharge(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "discharge_to", "resume_battery_operation")
    hass.states.async_set(FEED_IN, "0.10")
    await _automation(hass, "price_spike_discharge.yaml", {
        "powerwall": "entry1", "feed_in_price": FEED_IN, "threshold": 2, "floor_soc": 35,
        "power": 6000, "max_minutes": 30, "dispatch_active": DISPATCH, "operation_mode": MODE,
        "skip_autonomous": False})

    hass.states.async_set(FEED_IN, "4.50")
    await hass.async_block_till_done()
    assert [c.data for c in calls["discharge_to"]] == [
        {"config_entry_id": "entry1", "target_soc": 35, "power_watts": 6000, "max_minutes": 30}]

    hass.states.async_set(DISPATCH, "on", {"power_watts": 6000})
    hass.states.async_set(FEED_IN, "0.20")
    await hass.async_block_till_done()
    assert len(calls["resume_battery_operation"]) == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_time_of_use(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = _calls(hass, DOMAIN, "charge_to", "discharge_to", "resume_battery_operation")
    start = dt_util.start_of_local_day() + timedelta(hours=12)
    freezer.move_to(start)
    await _automation(hass, "time_of_use.yaml", {
        "powerwall": "entry1", "charge_start": "23:00:00", "charge_end": "05:00:00",
        "peak_start": "16:00:00", "peak_end": "21:00:00", "target_soc": 95, "floor_soc": 25})

    for hour in (16, 21, 23):
        freezer.move_to(dt_util.start_of_local_day(start) + timedelta(hours=hour))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert [c.data["max_minutes"] for c in calls["discharge_to"]] == [300]
    assert calls["discharge_to"][0].data["target_soc"] == 25
    assert [c.data["max_minutes"] for c in calls["charge_to"]] == [360]  # 23:00 -> 05:00
    assert len(calls["resume_battery_operation"]) == 1


async def test_grid_outage_alert(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "notify", "my_phone")
    await _automation(hass, "grid_outage_alert.yaml", {
        "notify_action": "notify.my_phone", "battery_level": LEVEL})
    hass.bus.async_fire("tesla_tedapi_grid_outage", {"phase": "started"})
    await hass.async_block_till_done()
    hass.bus.async_fire("tesla_tedapi_grid_outage", {"phase": "ended", "duration_seconds": 1500})
    await hass.async_block_till_done()
    messages = [c.data["message"] for c in calls["my_phone"]]
    assert messages == ["Grid outage: the house is on the Powerwall (battery 55 %).",
                        "Grid back after 25 min (battery 55 %)."]


def _amber(start, count: int, minutes: int, price) -> list[dict]:
    """Amber-shaped forecast: intervals start one second past the boundary."""
    return [{"start_time": (start + timedelta(minutes=minutes * k, seconds=1)).isoformat(),
             "end_time": (start + timedelta(minutes=minutes * (k + 1))).isoformat(),
             "per_kwh": price(k)} for k in range(count)]


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the 30-minute trigger
async def test_dynamic_price_tariff(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    from custom_components.tesla_tedapi import tariff  # noqa: PLC0415

    await hass.config.async_set_time_zone("Australia/Adelaide")
    freezer.move_to("2026-11-01T05:59:40+00:00")  # 16:29:40 local
    now = dt_util.utcnow().replace(minute=55, second=0, microsecond=0)  # 16:25 local
    half = now + timedelta(minutes=35)  # 06:30 UTC = 17:00 local
    buy = _amber(now, 7, 5, lambda k: 0.23) + _amber(half, 46, 30, lambda k: 0.30 + k / 100)
    sell = _amber(now, 7, 5, lambda k: 0.07) + _amber(half, 46, 30, lambda k: -0.02 if k < 3 else 0.10)
    # An entry without a start or end time is skipped, not an error.
    buy += [{"start_time": None, "end_time": half.isoformat(), "per_kwh": 9.0},
            {"start_time": now.isoformat(), "end_time": None, "per_kwh": 9.0}]
    hass.states.async_set("sensor.amber_general_forecast", "0.23", {"forecasts": buy})
    hass.states.async_set("sensor.amber_feed_in_forecast", "0.07", {"forecasts": sell})
    from homeassistant.core import SupportsResponse  # noqa: PLC0415

    sent = []

    def set_tariff(call):
        sent.append(call)
        return {"warnings": tariff.check_write(call.data["tou_settings"])}

    hass.services.async_register(DOMAIN, "set_tariff", set_tariff, supports_response=SupportsResponse.OPTIONAL)
    await _automation(hass, "dynamic_price_tariff.yaml", {"powerwall": "entry1", "dry_run": False})

    freezer.tick(timedelta(seconds=40))  # 16:30:20
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(sent) == 1
    data = sent[0].data
    assert data["dry_run"] is False and data["config_entry_id"] == "entry1"
    assert data["read_back"] == "once" and data["only_if_changed"] is True
    tou = data["tou_settings"]
    assert tariff.validate_write(tou) == []
    content = tou["tariff_content_v2"]
    periods = content["seasons"]["Summer"]["tou_periods"]
    assert len(periods) == 48 and periods["PERIOD_23_30"]["periods"][0]["toHour"] == 0
    rates = content["energy_charges"]["Summer"]["rates"]
    feed = content["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    assert rates["PERIOD_16_30"] == 0.23 and feed["PERIOD_16_30"] == 0.07  # the 5-minute prices
    assert rates["PERIOD_17_00"] == 0.30 and feed["PERIOD_17_00"] == -0.02
    assert rates["PERIOD_16_00"] == 0.75 and feed["PERIOD_16_00"] == 0.10  # past the forecast: the last known price
    # Every slot priced from the forecast: no gaps, no stale prices.
    assert tariff.check_write(tou) == []


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the 30-minute trigger
async def test_dynamic_price_tariff_refuses_a_thin_forecast(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    await hass.config.async_set_time_zone("Australia/Adelaide")
    freezer.move_to("2026-11-01T05:59:40+00:00")
    start = dt_util.utcnow().replace(minute=30, second=0, microsecond=0)
    hass.states.async_set("sensor.amber_general_forecast", "0.2",
                          {"forecasts": _amber(start, 12, 30, lambda k: 0.2)})  # 6 of 24 hours
    hass.states.async_set("sensor.amber_feed_in_forecast", "0.1", {"forecasts": []})
    calls = _calls(hass, DOMAIN, "set_tariff")
    notes = _calls(hass, "persistent_notification", "create")
    await _automation(hass, "dynamic_price_tariff.yaml", {"powerwall": "entry1", "dry_run": False})
    freezer.tick(timedelta(seconds=40))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert calls["set_tariff"] == []
    assert "without a price" in notes["create"][0].data["message"]


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the 30-minute trigger
@pytest.mark.parametrize(("allowed", "sent"), [(None, 1), (10, 0)])
async def test_dynamic_price_tariff_short_forecast(hass: HomeAssistant, blueprint_dir, freezer,
                                                   allowed: int | None, sent: int) -> None:
    """A forecast 15.5 hours long (Amber's at midday) leaves 17 half hours
    out: sent with the default of 24, not with 10 allowed."""
    await hass.config.async_set_time_zone("Australia/Adelaide")
    freezer.move_to("2026-11-01T05:59:40+00:00")
    start = dt_util.utcnow().replace(minute=30, second=0, microsecond=0)
    for entity, price in (("sensor.amber_general_forecast", 0.2), ("sensor.amber_feed_in_forecast", -0.03)):
        hass.states.async_set(entity, str(price), {"forecasts": _amber(start, 31, 30, lambda k, p=price: p)})
    calls = _calls(hass, DOMAIN, "set_tariff")
    inputs = {"powerwall": "entry1", "dry_run": False, **({} if allowed is None else {"max_missing": allowed})}
    await _automation(hass, "dynamic_price_tariff.yaml", inputs)
    freezer.tick(timedelta(seconds=40))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(calls["set_tariff"]) == sent
    if sent:
        rates = calls["set_tariff"][0].data["tou_settings"]["tariff_content_v2"]["sell_tariff"]["energy_charges"]
        assert set(rates["Summer"]["rates"].values()) == {-0.03}


async def _later(hass: HomeAssistant, minutes: int) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done()


async def _set(hass: HomeAssistant, entity_id: str, state: str, attributes: dict | None = None) -> None:
    hass.states.async_set(entity_id, state, attributes)
    await hass.async_block_till_done()


@pytest.fixture
async def loads(hass: HomeAssistant, blueprint_dir) -> str:
    """Two real loads (the pump on, the heater off) and the scene snapshot
    the blueprint restores them from."""
    for domain, config in (("homeassistant", {}), ("scene", {}), ("input_boolean", {"input_boolean": {
            "pump": {"initial": True}, "heater": {"initial": False}}})):
        assert await async_setup_component(hass, domain, config)
    hass.states.async_set(GRID, "on")
    await hass.async_block_till_done()
    return "scene.powerwall_shed_outage_load_shedding_yaml"


async def test_outage_load_shedding(hass: HomeAssistant, loads) -> None:
    await _automation(hass, "outage_load_shedding.yaml", {
        "grid_connected": GRID, "battery_level": LEVEL, "loads": [PUMP, HEATER], "minutes": 2})

    await _set(hass, GRID, "off")
    assert hass.states.get(PUMP).state == "on"  # not before 2 minutes
    await _later(hass, 3)
    assert (hass.states.get(PUMP).state, hass.states.get(HEATER).state) == ("off", "off")
    assert hass.states.get(loads) is not None

    # The battery level falling further doesn't take a second snapshot.
    await _set(hass, LEVEL, "40")
    await _set(hass, GRID, "on")
    assert (hass.states.get(PUMP).state, hass.states.get(HEATER).state) == ("on", "off")
    assert hass.states.get(loads) is None

    # An off-grid run started here isn't an outage.
    await _set(hass, GRID, "off", {"off_grid_run": True})
    await _later(hass, 6)
    assert hass.states.get(PUMP).state == "on"


async def test_outage_load_shedding_waits_for_the_battery_level(hass: HomeAssistant, loads) -> None:
    await _automation(hass, "outage_load_shedding.yaml", {
        "grid_connected": GRID, "battery_level": LEVEL, "loads": [PUMP, HEATER], "below": 50,
        "restore": False})

    await _set(hass, LEVEL, "45")  # low, but the grid is up
    await _set(hass, LEVEL, "55")
    await _set(hass, GRID, "off")
    await _later(hass, 2)
    assert hass.states.get(PUMP).state == "on"  # battery still at 55 %
    await _set(hass, LEVEL, "49")
    assert hass.states.get(PUMP).state == "off"

    await _set(hass, GRID, "on")
    assert hass.states.get(PUMP).state == "off"  # not put back
    assert hass.states.get(loads) is None  # ready for the next outage


async def test_storm_backup(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "start_max_backup", "cancel_max_backup")
    hass.states.async_set(WARNING, "off")
    await _automation(hass, "storm_backup.yaml", {"powerwall": "entry1", "warning": WARNING})

    await _set(hass, WARNING, "on")
    assert [c.data for c in calls["start_max_backup"]] == [{"config_entry_id": "entry1", "duration_minutes": 720}]
    # A warning sensor that drops out doesn't start it again or end it.
    await _set(hass, WARNING, "unavailable")
    await _set(hass, WARNING, "on")
    assert len(calls["start_max_backup"]) == 1
    assert calls["cancel_max_backup"] == []

    await _set(hass, WARNING, "off")
    assert [c.data for c in calls["cancel_max_backup"]] == [{"config_entry_id": "entry1"}]


async def test_storm_backup_can_run_its_time(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, DOMAIN, "start_max_backup", "cancel_max_backup")
    hass.states.async_set(WARNING, "off")
    await _automation(hass, "storm_backup.yaml", {
        "powerwall": "entry1", "warning": WARNING, "hours": 6, "cancel_when_clear": False})
    await _set(hass, WARNING, "on")
    await _set(hass, WARNING, "off")
    assert [c.data["duration_minutes"] for c in calls["start_max_backup"]] == [360]
    assert calls["cancel_max_backup"] == []


async def test_solar_surplus_load(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "homeassistant", "turn_on", "turn_off")
    hass.states.async_set(LEVEL, "97")
    hass.states.async_set(GRID_POWER, "150")
    await _automation(hass, "solar_surplus_load.yaml", {
        "battery_level": LEVEL, "grid_power": GRID_POWER, "load": {"entity_id": "switch.pool_pump"},
        "start_soc": 95, "export_watts": 1000, "minutes": 5, "import_watts": 200, "stop_soc": 80})

    await _set(hass, GRID_POWER, "-1500")
    assert calls["turn_on"] == []  # not before 5 minutes
    await _later(hass, 6)
    assert [c.data["entity_id"] for c in calls["turn_on"]] == [["switch.pool_pump"]]

    await _set(hass, GRID_POWER, "-300")  # the load uses the surplus: stays on
    await _later(hass, 12)
    assert calls["turn_off"] == []
    await _set(hass, GRID_POWER, "600")
    await _later(hass, 18)
    assert [c.data["entity_id"] for c in calls["turn_off"]] == [["switch.pool_pump"]]


async def test_solar_surplus_load_follows_the_battery_level(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "homeassistant", "turn_on", "turn_off")
    hass.states.async_set(LEVEL, "90")
    hass.states.async_set(GRID_POWER, "0")
    await _automation(hass, "solar_surplus_load.yaml", {
        "battery_level": LEVEL, "grid_power": GRID_POWER, "load": {"entity_id": "switch.pool_pump"}})

    await _set(hass, GRID_POWER, "-2000")
    await _later(hass, 6)
    assert calls["turn_on"] == []  # exporting, but the battery isn't full yet
    await _set(hass, LEVEL, "96")
    assert len(calls["turn_on"]) == 1

    await _set(hass, GRID_POWER, "-100")
    await _set(hass, LEVEL, "99")
    await _set(hass, LEVEL, "94")
    await _set(hass, LEVEL, "96")
    assert len(calls["turn_on"]) == 1  # battery full again, but nothing left to export
    await _set(hass, LEVEL, "79")
    assert len(calls["turn_off"]) == 1


BATTERY_POWER, AMPS, CHARGE, CABLE = ("sensor.powerwall_battery_power", "number.car_charging_current",
                                      "switch.car_charge", "binary_sensor.car_charge_cable")


async def _ev(hass: HomeAssistant, freezer, *, amps: str = "8", charge: str | None = "on", grid: str = "0",
              battery: str = "0", level: str = "90", **inputs) -> dict:
    """The surplus charging automation with a stand-in car: its charging
    current, and its charging switch unless `charge` is None."""
    freezer.move_to("2026-11-16T00:00:01+00:00")  # its 30-second runs come at :00 and :30
    calls = {**_calls(hass, "number", "set_value"), **_calls(hass, "switch", "turn_on", "turn_off")}
    for entity_id, state in ((GRID_POWER, grid), (BATTERY_POWER, battery), (LEVEL, level), (AMPS, amps)):
        hass.states.async_set(entity_id, state)
    if charge is not None:
        hass.states.async_set(CHARGE, charge)
        inputs["charge_switch"] = CHARGE
    await _automation(hass, "solar_surplus_ev_charging.yaml", {
        "grid_power": GRID_POWER, "battery_power": BATTERY_POWER, "battery_level": LEVEL,
        "charging_current": AMPS, **inputs})
    return calls


async def _pass(hass: HomeAssistant, freezer, seconds: int, *, poll: bool = True) -> None:
    """Time passes in 10-second steps, each with a new grid reading (the same
    value, unless `poll` is off): the automation looks every 30 s, and every
    10 s while it holds a start or a stop. It waits in a delay then, so the
    loop is run by hand (see _settle)."""
    for _ in range(seconds // 10):
        freezer.tick(timedelta(seconds=10))
        if poll:
            hass.states.async_set(GRID_POWER, hass.states.get(GRID_POWER).state)
        async_fire_time_changed(hass)
        for _ in range(20):
            await asyncio.sleep(0)


def _amps(calls: dict) -> list:
    return [c.data["value"] for c in calls["set_value"]]


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the 30-second trigger
async def test_solar_surplus_ev_charging_follows_the_surplus(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Up by the whole amps the export covers, down by the amps the grid or
    the battery supplies, not more often than the interval, within the limits."""
    calls = await _ev(hass, freezer, grid="-1500")
    await _pass(hass, freezer, 30)
    assert _amps(calls) == []  # the current changed (was set) 30 s ago: not yet
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [14]  # 1500 W / 230 V = 6 A more
    assert calls["set_value"][0].data["entity_id"] == [AMPS]

    hass.states.async_set(AMPS, "14")
    hass.states.async_set(GRID_POWER, "-200")  # less than one amp: left alone
    await _pass(hass, freezer, 90)
    assert _amps(calls) == [14]
    hass.states.async_set(BATTERY_POWER, "700")  # the Powerwall feeds the car: 500 W short
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [14, 11]

    hass.states.async_set(AMPS, "11")
    hass.states.async_set(BATTERY_POWER, "0")
    hass.states.async_set(GRID_POWER, "80")  # a small import: left alone
    await _pass(hass, freezer, 90)
    assert _amps(calls) == [14, 11]
    hass.states.async_set(GRID_POWER, "-9000")
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [14, 11, 16]  # Highest current

    hass.states.async_set(AMPS, "16", {"max": 13})  # the car's own maximum
    await _pass(hass, freezer, 60)
    assert _amps(calls) == [14, 11, 16, 13]
    hass.states.async_set(AMPS, "13", {"max": 13})
    hass.states.async_set(GRID_POWER, "6000")
    await _pass(hass, freezer, 60)
    assert _amps(calls) == [14, 11, 16, 13, 6]  # Lowest current
    assert calls["turn_on"] == [] and calls["turn_off"] == []


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_three_phase(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = await _ev(hass, freezer, grid="-3000", phases=3, voltage=240, max_amps=32, interval=30)
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [12]  # 3000 W / (3 x 240 V) = 4 A more


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_one_change_per_reading(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Readings minutes apart (cloud only): a reading from before the last
    change of the current, or the switch, isn't acted on again."""
    calls = await _ev(hass, freezer, grid="-1500", interval=30)
    await _pass(hass, freezer, 60, poll=False)
    assert _amps(calls) == []  # read when the current was set
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [14]
    hass.states.async_set(AMPS, "14")
    await _pass(hass, freezer, 120, poll=False)
    assert _amps(calls) == [14]  # the export of before the change
    hass.states.async_set(GRID_POWER, "-1500")
    hass.states.async_set(CHARGE, "off")
    hass.states.async_set(CHARGE, "on")
    await _pass(hass, freezer, 120, poll=False)
    assert _amps(calls) == [14]
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [14, 16]


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_starts_and_stops(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Charging starts at the lowest current once the surplus has covered it
    for the hold time, and stops once it has fallen short there for as long."""
    calls = await _ev(hass, freezer, amps="16", charge="off", grid="-2000", hold_minutes=1)
    await _pass(hass, freezer, 80)
    assert _amps(calls) == [] and calls["turn_on"] == []  # not before a minute
    await _pass(hass, freezer, 10)
    assert _amps(calls) == [6]
    assert [c.data["entity_id"] for c in calls["turn_on"]] == [[CHARGE]]

    hass.states.async_set(CHARGE, "on")
    hass.states.async_set(AMPS, "6")
    hass.states.async_set(GRID_POWER, "-620")  # 2000 W less the car's 1380 W
    await _pass(hass, freezer, 60)
    assert _amps(calls) == [6, 8]  # then it follows the surplus
    hass.states.async_set(AMPS, "8")
    hass.states.async_set(GRID_POWER, "900")  # clouds
    await _pass(hass, freezer, 60)
    assert _amps(calls) == [6, 8, 6]
    hass.states.async_set(AMPS, "6")
    hass.states.async_set(GRID_POWER, "440")  # still short at the lowest current
    await _pass(hass, freezer, 80)
    assert calls["turn_off"] == []
    await _pass(hass, freezer, 20)
    assert [c.data["entity_id"] for c in calls["turn_off"]] == [[CHARGE]]
    assert len(calls["turn_on"]) == 1

    # Stopped, the car's 1380 W are back: 940 W of surplus, not enough to start again.
    hass.states.async_set(CHARGE, "off")
    hass.states.async_set(GRID_POWER, "-940")
    await _pass(hass, freezer, 180)
    assert len(calls["turn_on"]) == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_hold_starts_over(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """A start or a stop is dropped when the surplus doesn't last the hold
    time, and the time starts again."""
    calls = await _ev(hass, freezer, charge="off", grid="-2000", hold_minutes=1)
    await _pass(hass, freezer, 60)
    hass.states.async_set(GRID_POWER, "-300")  # a cloud
    await _pass(hass, freezer, 20)
    hass.states.async_set(GRID_POWER, "-2000")
    await _pass(hass, freezer, 60)
    assert calls["turn_on"] == []
    await _pass(hass, freezer, 40)
    assert len(calls["turn_on"]) == 1

    hass.states.async_set(CHARGE, "on")
    hass.states.async_set(AMPS, "6")
    hass.states.async_set(GRID_POWER, "500")
    await _pass(hass, freezer, 60)
    hass.states.async_set(GRID_POWER, "-50")  # the sun is back
    await _pass(hass, freezer, 120)
    assert calls["turn_off"] == []
    # Switched off by hand during the hold: nothing left to stop.
    hass.states.async_set(GRID_POWER, "500")
    await _pass(hass, freezer, 40)
    hass.states.async_set(CHARGE, "unavailable")
    await _pass(hass, freezer, 120)
    assert calls["turn_off"] == [] and len(calls["turn_on"]) == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_without_a_switch(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Only the current: down to the lowest, where it stays."""
    calls = await _ev(hass, freezer, charge=None, grid="3000", hold_minutes=0, interval=30)
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [6]
    hass.states.async_set(AMPS, "6")
    await _pass(hass, freezer, 120)
    assert _amps(calls) == [6] and calls["turn_off"] == []


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_powerwall_first(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Below the level to fill first, what the Powerwall charges with isn't
    the car's; from that level on it is."""
    calls = await _ev(hass, freezer, battery="-3000", level="60", min_soc=80, interval=30)
    await _pass(hass, freezer, 60)
    assert _amps(calls) == []
    hass.states.async_set(BATTERY_POWER, "400")  # and it never feeds the car
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [6]
    hass.states.async_set(AMPS, "6")
    hass.states.async_set(BATTERY_POWER, "-3000")
    hass.states.async_set(LEVEL, "80")
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [6, 16]  # 3000 W / 230 V = 13 A more, capped


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_leaves_it_alone(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """A missing reading, an unplugged or full car, a battery dispatch: no
    change. A freeze isn't a dispatch that sends power to the grid."""
    calls = await _ev(hass, freezer, grid="-3000", interval=30, hold_minutes=0,
                      ready=[CABLE, "sensor.car_charging"], dispatch_active=DISPATCH)
    hass.states.async_set(CABLE, "on")
    hass.states.async_set("sensor.car_charging", "charging")
    for entity_id, state, back in ((GRID_POWER, "unavailable", "-3000"), (BATTERY_POWER, "unknown", "0"),
                                   (LEVEL, "unavailable", "90"), (AMPS, "unavailable", "8"),
                                   (CABLE, "off", "on"), ("sensor.car_charging", "complete", "charging"),
                                   (CHARGE, "unavailable", "on")):
        hass.states.async_set(entity_id, state)
        await _pass(hass, freezer, 60)
        assert _amps(calls) == [], entity_id
        hass.states.async_set(entity_id, back)
    hass.states.async_set(DISPATCH, "on", {"power_watts": 5000, "freeze": None})
    await _pass(hass, freezer, 60)
    assert _amps(calls) == []
    hass.states.async_set(DISPATCH, "on", {"power_watts": 0, "freeze": "discharge"})
    await _pass(hass, freezer, 30)
    assert _amps(calls) == [16]
    assert calls["turn_on"] == [] and calls["turn_off"] == []


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_solar_surplus_ev_charging_starts_a_sleeping_car(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """The current isn't known while the car sleeps: charging still starts."""
    calls = await _ev(hass, freezer, amps="unavailable", charge="off", grid="-2000", hold_minutes=0, ready=CABLE)
    await _pass(hass, freezer, 30)
    assert calls["turn_on"] == []  # nothing says it's plugged in
    hass.states.async_set(CABLE, "on")
    await _pass(hass, freezer, 30)
    assert len(calls["turn_on"]) == 1


CHARGER, CHARGER_2 = "sensor.wall_connector_power", "sensor.second_charger_power"
FROZEN = {"power_watts": 0, "freeze": "charge_only"}


async def _hold(hass: HomeAssistant, freezer, power: str = "0", **inputs) -> dict:
    """The automation that keeps the battery out of car charging, with a
    stand-in charger power sensor."""
    freezer.move_to("2026-11-16T00:01:00+00:00")  # clear of the 5-minute trigger
    calls = _calls(hass, DOMAIN, "freeze_battery", "resume_battery_operation")
    hass.states.async_set(CHARGER, power, {"unit_of_measurement": "W"})
    await _automation(hass, "ev_charging_battery_hold.yaml", {
        "powerwall": "entry1", "charger_power": [CHARGER], "dispatch_active": DISPATCH, **inputs})
    return calls


async def _minutes(hass: HomeAssistant, freezer, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _freeze_ends(minutes: float) -> dict:
    return {**FROZEN, "ends": (dt_util.utcnow() + timedelta(minutes=minutes)).isoformat()}


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the 5-minute trigger
async def test_ev_charging_battery_hold(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = await _hold(hass, freezer)
    await _set(hass, CHARGER, "7200", {"unit_of_measurement": "W"})
    assert calls["freeze_battery"] == []  # not before a minute
    await _minutes(hass, freezer, 1.5)
    assert [c.data for c in calls["freeze_battery"]] == [
        {"config_entry_id": "entry1", "direction": "charge_only", "duration_seconds": 1800}]

    # Renewed once it has less than 10 minutes left, while the car charges.
    await _set(hass, DISPATCH, "on", _freeze_ends(30))
    await _minutes(hass, freezer, 5)
    assert len(calls["freeze_battery"]) == 1
    await _set(hass, DISPATCH, "on", _freeze_ends(9))
    await _minutes(hass, freezer, 5)
    assert len(calls["freeze_battery"]) == 2

    # A short pause in the charge doesn't end it; five minutes below does.
    await _set(hass, DISPATCH, "on", _freeze_ends(30))
    await _set(hass, CHARGER, "40", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, 2)
    await _set(hass, CHARGER, "7100", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, 4)
    assert calls["resume_battery_operation"] == []
    await _set(hass, CHARGER, "40", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, 5.5)
    assert [c.data for c in calls["resume_battery_operation"]] == [{"config_entry_id": "entry1"}]
    assert len(calls["freeze_battery"]) == 2


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_ev_charging_battery_hold_leaves_another_dispatch_alone(hass: HomeAssistant, blueprint_dir,
                                                                      freezer) -> None:
    calls = await _hold(hass, freezer, start_after=0)
    await _set(hass, DISPATCH, "on", {"power_watts": 5000, "freeze": None})
    await _set(hass, CHARGER, "7200", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, 5)
    assert calls["freeze_battery"] == []
    # The car stops meanwhile: the other dispatch isn't ended.
    await _set(hass, CHARGER, "0", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, 6)
    assert calls["resume_battery_operation"] == []
    # It ends while the car charges again: the freeze starts 10 seconds later.
    await _set(hass, CHARGER, "7200", {"unit_of_measurement": "W"})
    assert calls["freeze_battery"] == []
    await _set(hass, DISPATCH, "off")
    await _minutes(hass, freezer, 0.5)
    assert len(calls["freeze_battery"]) == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_ev_charging_battery_hold_car_already_charging(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Two chargers, one in kW: their sum counts. A car that charged before
    the automation started is seen at the next 5-minute check."""
    hass.states.async_set(CHARGER_2, "0.7", {"unit_of_measurement": "kW"})
    calls = await _hold(hass, freezer, power="600", charger_power=[CHARGER, CHARGER_2], threshold=1200,
                        freeze_minutes=60)
    assert calls["freeze_battery"] == []
    await _minutes(hass, freezer, 5)
    assert [c.data["duration_seconds"] for c in calls["freeze_battery"]] == [3600]
    await _set(hass, DISPATCH, "on", _freeze_ends(60))
    await _set(hass, CHARGER_2, "0.5", {"unit_of_measurement": "kW"})  # 1100 W together
    await _minutes(hass, freezer, 5.5)
    assert len(calls["resume_battery_operation"]) == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_ev_charging_battery_hold_charger_unavailable(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = await _hold(hass, freezer, charger_power=CHARGER, stop_after=2)
    await _set(hass, CHARGER, "11000", {"unit_of_measurement": "W"})
    await _minutes(hass, freezer, 1.5)
    assert len(calls["freeze_battery"]) == 1
    await _set(hass, DISPATCH, "on", _freeze_ends(30))
    await _set(hass, CHARGER, "unavailable")
    await _minutes(hass, freezer, 2.5)
    assert len(calls["resume_battery_operation"]) == 1


async def test_problem_alert(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "notify", "my_phone")
    hass.states.async_set(PROBLEM, "off", {"problems": []})
    await _automation(hass, "problem_alert.yaml", {"problem": PROBLEM, "notify_action": "notify.my_phone"})

    await _set(hass, PROBLEM, "on", {"problems": [
        {"alert": "BatteryComms", "description": "A battery isn't answering", "severity": "warning"},
        {"alert": "PVS_a018", "description": "Solar input fault", "severity": "fault"}]})
    await _set(hass, PROBLEM, "unavailable")  # a reload doesn't repeat it
    await _set(hass, PROBLEM, "on", {"problems": []})
    await _set(hass, PROBLEM, "off", {"problems": []})
    assert [(c.data["title"], c.data["message"]) for c in calls["my_phone"]] == [
        ("Powerwall", "A battery isn't answering; Solar input fault"), ("Powerwall", "The problem has cleared.")]


async def test_problem_alert_without_the_all_clear(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "notify", "notify")
    hass.states.async_set(PROBLEM, "off")
    await _automation(hass, "problem_alert.yaml", {"problem": PROBLEM, "notify_cleared": False})
    await _set(hass, PROBLEM, "on")
    await _set(hass, PROBLEM, "off")
    assert [c.data["message"] for c in calls["notify"]] == ["The Powerwall reports a problem."]


async def test_low_battery_alert(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "notify", "my_phone")
    hass.states.async_set(GRID, "on")
    await _automation(hass, "low_battery_alert.yaml", {
        "battery_level": LEVEL, "grid_connected": GRID, "threshold": 20, "notify_action": "notify.my_phone"})

    await _set(hass, LEVEL, "15")
    assert calls["my_phone"] == []  # the grid is up
    await _set(hass, GRID, "off")  # an outage with the battery already low
    await _set(hass, LEVEL, "30")
    await _set(hass, LEVEL, "18.5")
    await _set(hass, GRID, "on")
    await _set(hass, LEVEL, "60")
    await _set(hass, GRID, "off")  # an outage with enough in the battery
    assert [c.data["message"] for c in calls["my_phone"]] == [
        "Battery at 15 % and the grid is down.", "Battery at 18.5 % and the grid is down."]


async def test_low_battery_alert_with_the_grid_up(hass: HomeAssistant, blueprint_dir) -> None:
    calls = _calls(hass, "notify", "notify")
    hass.states.async_set(GRID, "on")
    await _automation(hass, "low_battery_alert.yaml", {
        "battery_level": LEVEL, "grid_connected": GRID, "only_outage": False})
    await _set(hass, LEVEL, "19")
    await _set(hass, LEVEL, "unavailable")
    await _set(hass, GRID, "off")
    assert [c.data["message"] for c in calls["notify"]] == ["Battery at 19 %."]


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_backup_reserve_schedule(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = _calls(hass, "number", "set_value")
    monday = dt_util.start_of_local_day(dt_util.parse_datetime("2026-11-16T12:00:00+00:00"))
    freezer.move_to(monday + timedelta(hours=12))
    await _automation(hass, "backup_reserve_schedule.yaml", {
        "backup_reserve": RESERVE, "start": "22:00:00", "end": "06:00:00", "reserve_inside": 70,
        "reserve_outside": 10, "weekdays": ["mon", "wed"]})

    # Monday 22:00 and Tuesday 06:00 (Monday's window), then Tuesday 22:00
    # and Wednesday 06:00 (Tuesday has no window), then Wednesday 22:00.
    for hours in (22, 30, 46, 54, 70):
        freezer.move_to(monday + timedelta(hours=hours))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert [(c.data["entity_id"], c.data["value"]) for c in calls["set_value"]] == [
        ([RESERVE], 70), ([RESERVE], 10), ([RESERVE], 70)]


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_backup_reserve_schedule_within_a_day(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = _calls(hass, "number", "set_value")
    saturday = dt_util.start_of_local_day(dt_util.parse_datetime("2026-11-14T12:00:00+00:00"))
    freezer.move_to(saturday + timedelta(hours=12))
    await _automation(hass, "backup_reserve_schedule.yaml", {
        "backup_reserve": RESERVE, "weekdays": ["mon", "tue", "wed", "thu", "fri"]})

    for hours in (14, 17, 24 + 14, 24 + 17, 48 + 14, 48 + 17):  # Saturday, Sunday, Monday
        freezer.move_to(saturday + timedelta(hours=hours))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert [c.data["value"] for c in calls["set_value"]] == [80, 20]


BATTERY_PLAN, GRID_PLAN = "sensor.battery_active_power", "sensor.grid_active_power"


async def _settle(hass: HomeAssistant, freezer, seconds: float = 3) -> None:
    """Let the runs start (they wait 2 s), then move time past the wait.
    async_block_till_done would wait for a delay itself, also one a time
    trigger starts here, so the loop is run by hand."""
    for _ in range(10):
        await asyncio.sleep(0)
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    for _ in range(20):
        await asyncio.sleep(0)


async def _set_plan(hass: HomeAssistant, freezer, battery: float, grid: float, unit: str = "W") -> None:
    hass.states.async_set(BATTERY_PLAN, str(battery), {"unit_of_measurement": unit})
    hass.states.async_set(GRID_PLAN, str(grid), {"unit_of_measurement": unit})
    await _settle(hass, freezer)


async def _plan(hass: HomeAssistant, freezer, **inputs) -> dict:
    freezer.move_to("2026-11-16T00:01:00+00:00")  # clear of the 5-minute trigger
    calls = _calls(hass, DOMAIN, "dispatch_battery_power", "resume_battery_operation")
    await _automation(hass, "follow_energy_plan.yaml", {
        "powerwall": "entry1", "battery_plan": BATTERY_PLAN, "grid_plan": GRID_PLAN,
        "dispatch_active": DISPATCH, **inputs})
    return calls


def _powers(calls: dict) -> list:
    return [c.data["power_watts"] for c in calls["dispatch_battery_power"]]


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the 5-minute trigger
async def test_follow_energy_plan_emhass(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """EMHASS (W): charging while importing charges at the planned power,
    capped; exporting from the battery discharges; importing with the battery
    idle holds it at 0 W. Both sensors updating together send one dispatch."""
    calls = await _plan(hass, freezer)
    await _set_plan(hass, freezer, -3040, 4000)
    assert _powers(calls) == [-3000]
    assert calls["dispatch_battery_power"][-1].data["duration_seconds"] == 600
    assert calls["dispatch_battery_power"][-1].data["config_entry_id"] == "entry1"
    await _set_plan(hass, freezer, -9000, 9500)
    assert _powers(calls)[-1] == -5000  # Largest battery power
    await _set_plan(hass, freezer, 2460, -1500)
    assert _powers(calls)[-1] == 2500
    await _set_plan(hass, freezer, 40, 1200)
    assert _powers(calls) == [-3000, -5000, 2500, 0]
    assert calls["resume_battery_operation"] == []


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_follow_energy_plan_haeo_kw(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """HAEO (kW) is scaled to W; with Export at full power an export runs at
    the largest power."""
    calls = await _plan(hass, freezer, max_power=10000, full_rate_export=True)
    await _set_plan(hass, freezer, -2.0, 2.6, "kW")
    assert _powers(calls) == [-2000]
    await _set_plan(hass, freezer, 1.2, -3.0, "kW")
    assert _powers(calls) == [-2000, 10000]


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_follow_energy_plan_normal(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Solar charging the battery, a balanced house or an unavailable plan:
    the battery is handed back, only if a dispatch is running."""
    calls = await _plan(hass, freezer)
    await _set_plan(hass, freezer, -2000, -600)  # solar to the battery and the grid
    assert calls["dispatch_battery_power"] == [] and calls["resume_battery_operation"] == []
    hass.states.async_set(DISPATCH, "on")
    await _set_plan(hass, freezer, 500, 0)  # battery covers the house
    assert len(calls["resume_battery_operation"]) == 1
    assert calls["resume_battery_operation"][0].data["config_entry_id"] == "entry1"
    hass.states.async_set(GRID_PLAN, "unavailable")
    await _settle(hass, freezer)
    assert len(calls["resume_battery_operation"]) == 2
    assert calls["dispatch_battery_power"] == []


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_follow_energy_plan_too_old(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """The dispatch is re-sent every 5 minutes; a plan older than the limit
    counts as no plan."""
    calls = await _plan(hass, freezer, max_age=30)
    await _set_plan(hass, freezer, -3000, 4100)
    assert _powers(calls) == [-3000]
    hass.states.async_set(DISPATCH, "on")
    await _settle(hass, freezer, 4 * 60)  # 00:05
    await _settle(hass, freezer)
    assert _powers(calls) == [-3000, -3000]
    for _ in range(6):  # to 00:35
        await _settle(hass, freezer, 5 * 60)
        await _settle(hass, freezer)
    assert _powers(calls) == [-3000] * 7
    assert len(calls["resume_battery_operation"]) == 1


HEALTH, NETWORK = "sensor.powerwall_setup_health", "sensor.powerwall_network_connection"


async def _spin() -> None:
    """The alert waits for the connection to return, so async_block_till_done
    would wait for that too: the loop is run by hand."""
    for _ in range(20):
        await asyncio.sleep(0)


async def _cset(hass: HomeAssistant, entity_id: str, state: str, attributes: dict | None = None) -> None:
    hass.states.async_set(entity_id, state, attributes)
    await _spin()


async def _advance(hass: HomeAssistant, freezer, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await _spin()


async def test_connection_alert(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = _calls(hass, "notify", "my_phone")
    hass.states.async_set(HEALTH, "ok", {"problems": []})
    hass.states.async_set(NETWORK, "wifi")
    await _automation(hass, "connection_alert.yaml", {
        "setup_health": HEALTH, "network_connection": NETWORK, "notify_action": "notify.my_phone"})
    messages = lambda: [c.data["message"] for c in calls["my_phone"]]  # noqa: E731

    # A short gap: nothing.
    await _cset(hass, HEALTH, "degraded", {"problems": ["gateway_reachable"]})
    await _advance(hass, freezer, 5)
    await _cset(hass, HEALTH, "ok", {"problems": []})
    await _advance(hass, freezer, 20)
    assert messages() == []
    # Unreachable for the delay: an alert, then one when it answers again.
    await _cset(hass, HEALTH, "degraded", {"problems": ["gateway_reachable"]})
    await _advance(hass, freezer, 11)
    assert messages() == ["Home Assistant hasn't reached the Powerwall gateway for 10 minutes. Its readings are "
                          "unavailable, and settings changes go through the cloud backup if you have one."]
    await _cset(hass, HEALTH, "degraded", {"problems": ["cloud_backup"]})  # another problem: it answers
    # 10, not 11: the test clock jumped 11 minutes, so the alert ran a minute late.
    assert messages()[1] == "The Powerwall gateway answers again, after about 10 minutes."
    # Another problem alone isn't an unreachable gateway.
    await _advance(hass, freezer, 30)
    assert len(messages()) == 2

    # On cellular for 15 minutes, then back on Ethernet.
    await _cset(hass, NETWORK, "cellular")
    await _advance(hass, freezer, 16)
    assert messages()[2] == ("The Powerwall gateway has been on its cellular connection for 15 minutes: "
                             "its Wi-Fi or Ethernet internet is down.")
    await _cset(hass, NETWORK, "unavailable")
    assert len(messages()) == 3
    await _cset(hass, NETWORK, "ethernet")
    assert messages()[3] == "The Powerwall gateway is back on Ethernet, after about 15 minutes on cellular."
    assert all(c.data["title"] == "Powerwall" for c in calls["my_phone"])


async def test_connection_alert_sensor_unavailable(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    """Without a cloud backup a failed poll makes Setup health unavailable:
    that counts as unreachable, with the same delay, until it reports ok."""
    calls = _calls(hass, "notify", "notify")
    hass.states.async_set(HEALTH, "ok", {"problems": []})
    await _automation(hass, "connection_alert.yaml", {"setup_health": HEALTH})
    messages = lambda: [c.data["message"] for c in calls["notify"]]  # noqa: E731

    # A short gap: nothing.
    await _cset(hass, HEALTH, "unavailable")
    await _advance(hass, freezer, 5)
    await _cset(hass, HEALTH, "ok", {"problems": []})
    await _advance(hass, freezer, 20)
    assert messages() == []
    # Unavailable for the delay: an alert.
    await _cset(hass, HEALTH, "unavailable")
    await _advance(hass, freezer, 11)
    assert messages() == ["Home Assistant hasn't reached the Powerwall gateway for 10 minutes. Its readings are "
                          "unavailable, and settings changes go through the cloud backup if you have one."]
    # Still not back while it's unknown or reports the gateway unreachable.
    await _cset(hass, HEALTH, "unknown")
    await _cset(hass, HEALTH, "degraded", {"problems": ["gateway_reachable"]})
    await _advance(hass, freezer, 5)
    assert len(messages()) == 1
    await _cset(hass, HEALTH, "ok", {"problems": []})
    # 15, not 16: the test clock jumped 11 minutes, so the alert ran a minute late.
    assert messages()[1] == "The Powerwall gateway answers again, after about 15 minutes."


async def test_connection_alert_without_network_or_all_clear(hass: HomeAssistant, blueprint_dir, freezer) -> None:
    calls = _calls(hass, "notify", "notify")
    hass.states.async_set(HEALTH, "ok", {"problems": []})
    hass.states.async_set(NETWORK, "wifi")
    await _automation(hass, "connection_alert.yaml", {
        "setup_health": HEALTH, "minutes": 3, "notify_restored": False})
    await _cset(hass, NETWORK, "cellular")  # no network sensor chosen
    await _advance(hass, freezer, 30)
    assert calls["notify"] == []
    await _cset(hass, HEALTH, "degraded", {"problems": ["gateway_reachable"]})
    await _advance(hass, freezer, 4)
    await _cset(hass, HEALTH, "ok", {"problems": []})
    assert [c.data["message"] for c in calls["notify"]] == [
        "Home Assistant hasn't reached the Powerwall gateway for 3 minutes. Its readings are unavailable, "
        "and settings changes go through the cloud backup if you have one."]


ALERTS = "sensor.powerwall_alerts"


async def _calibration_alert(hass: HomeAssistant, inputs: dict | None = None, *, refuse: bool = False):
    """The calibration alert with the Alerts sensor on a config entry, a
    phone and a mocked delay action that answers like the integration."""
    from homeassistant.core import SupportsResponse  # noqa: PLC0415
    from homeassistant.exceptions import HomeAssistantError  # noqa: PLC0415
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415
    from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: PLC0415

    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry1")
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("sensor", DOMAIN, "din_alerts", suggested_object_id="powerwall_alerts",
                                           config_entry=entry)
    hass.states.async_set(ALERTS, "1", _alert_attrs("SystemConnectedToGrid"))
    phone = _calls(hass, "notify", "my_phone")["my_phone"]
    delays = []

    def delay(call):
        delays.append(call)
        if refuse:
            raise HomeAssistantError("The Powerwall's firmware doesn't support this command.")
        return {"status": {"calibration_delays_left": 2, "max_calibration_delays": 3}}

    hass.services.async_register(DOMAIN, "delay_battery_calibration", delay,
                                 supports_response=SupportsResponse.OPTIONAL)
    await _automation(hass, "calibration_alert.yaml", {
        "alerts": ALERTS, "notify_action": "notify.my_phone", **(inputs or {})})
    return phone, delays


async def _yield() -> None:
    """Let a run reach its wait for a button: async_block_till_done would wait
    for the answer itself."""
    for _ in range(20):
        await asyncio.sleep(0)


def _alert_attrs(*codes: str, held: tuple[str, ...] = ()) -> dict:
    """The Alerts sensor's attributes: the gateway's list, and the
    integration's details, which also keep `held` alerts."""
    return {"alerts": list(codes), "details": [{"alert": code} for code in (*codes, *held)]}


async def _raise(hass: HomeAssistant, *codes: str, held: tuple[str, ...] = ()) -> None:
    hass.states.async_set(ALERTS, str(len(codes) + 1), _alert_attrs("SystemConnectedToGrid", *codes, held=held))
    await _yield()


async def _press(hass: HomeAssistant, phone: list, button: int) -> None:
    action = phone[0].data["data"]["actions"][button]["action"]
    hass.bus.async_fire("mobile_app_notification_action", {"action": action})
    await hass.async_block_till_done()


async def test_calibration_alert_postpones(hass: HomeAssistant, blueprint_dir) -> None:
    phone, delays = await _calibration_alert(hass, {"delay_hours": 48})
    await _raise(hass, "CalibrationRequested")
    assert len(phone) == 1
    assert phone[0].data["message"].endswith("Postpone it by 48 h?")
    assert [a["title"] for a in phone[0].data["data"]["actions"]] == ["Postpone 48 h", "Let it run"]
    await _press(hass, phone, 0)
    assert len(delays) == 1
    assert delays[0].data == {"delay_hours": 48, "config_entry_id": "entry1"}
    assert phone[1].data["message"] == "Calibration postponed by 48 h. Postponements left: 2."


async def test_calibration_alert_let_it_run(hass: HomeAssistant, blueprint_dir) -> None:
    phone, delays = await _calibration_alert(hass)
    await _raise(hass, "CalibrationRequested")
    await _press(hass, phone, 1)
    assert delays == [] and len(phone) == 1


async def test_calibration_alert_says_when_it_is_refused(hass: HomeAssistant, blueprint_dir) -> None:
    phone, delays = await _calibration_alert(hass, refuse=True)
    await _raise(hass, "CalibrationRequested")
    await _press(hass, phone, 0)
    assert len(delays) == 1 and delays[0].data["delay_hours"] == 24
    assert phone[1].data["message"].startswith("The Powerwall didn't take the postponement")


async def test_calibration_alert_no_answer(hass: HomeAssistant, blueprint_dir) -> None:
    phone, delays = await _calibration_alert(hass, {"response_timeout": {"minutes": 5}})
    await _raise(hass, "CalibrationRequested")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await _yield()
    hass.bus.async_fire("mobile_app_notification_action", {"action": phone[0].data["data"]["actions"][0]["action"]})
    await hass.async_block_till_done()
    assert delays == [] and len(phone) == 1


async def test_calibration_alert_only_for_a_new_request(hass: HomeAssistant, blueprint_dir) -> None:
    phone, _ = await _calibration_alert(hass)
    await _raise(hass, "CalibrationRequested")
    await _raise(hass, "CalibrationRequested", "BackfeedLimited")  # still listed: not asked again
    assert len(phone) == 1
    # One reading without it, which the integration keeps in details: not asked again.
    await _raise(hass, held=("CalibrationRequested",))
    await _raise(hass, "CalibrationRequested")
    assert len(phone) == 1
    # After the gateway was unreachable (or a restart), a request already there isn't new.
    hass.states.async_set(ALERTS, "unavailable", {})
    await _yield()
    await _raise(hass, "CalibrationRequested")
    assert len(phone) == 1
    await _press(hass, phone, 1)  # ends the first run's wait


async def test_calibration_alert_calibrating(hass: HomeAssistant, blueprint_dir) -> None:
    phone, delays = await _calibration_alert(hass)
    await _raise(hass, "CalibrationRequested")
    await _press(hass, phone, 1)
    await _raise(hass, "CalibrationRequested", "BatteryCalibration")
    assert len(phone) == 2 and "actions" not in phone[1].data.get("data", {})
    assert phone[1].data["message"].startswith("The Powerwall is calibrating its battery.")
    assert delays == []


@pytest.mark.parametrize("notify_calibrating", [True, False])
async def test_calibration_alert_request_and_calibrating_together(hass: HomeAssistant, blueprint_dir,
                                                                  notify_calibrating) -> None:
    """Both new in one update: the offer to postpone, not the plain message
    (and not nothing, with the calibrating message off)."""
    phone, delays = await _calibration_alert(hass, {"notify_calibrating": notify_calibrating})
    await _raise(hass, "CalibrationRequested", "BatteryCalibration")
    assert len(phone) == 1
    assert [a["title"] for a in phone[0].data["data"]["actions"]] == ["Postpone 24 h", "Let it run"]
    await _press(hass, phone, 0)
    assert len(delays) == 1


async def test_calibration_alert_follows_the_calibrating_sensor(hass: HomeAssistant, blueprint_dir) -> None:
    """#70: requested days ahead, and BatteryCalibration never listed."""
    sensor = "binary_sensor.battery_calibrating"
    hass.states.async_set(sensor, "off")
    phone, delays = await _calibration_alert(hass, {"calibrating_sensor": sensor})
    await _raise(hass, "CalibrationRequested")
    assert phone[0].data["title"] == "Powerwall calibration requested"
    await _press(hass, phone, 1)
    hass.states.async_set(sensor, "on")
    await _yield()
    assert len(phone) == 2 and phone[1].data["message"].startswith("The Powerwall is calibrating its battery.")
    # The alert too: told once. Nor after a restart, while it still runs.
    await _raise(hass, "CalibrationRequested", "BatteryCalibration")
    hass.states.async_set(sensor, "unavailable")
    await _yield()
    hass.states.async_set(sensor, "on")
    await _yield()
    assert len(phone) == 2 and delays == []


async def test_calibration_alert_sensor_with_the_message_off(hass: HomeAssistant, blueprint_dir) -> None:
    sensor = "binary_sensor.battery_calibrating"
    hass.states.async_set(sensor, "off")
    phone, _ = await _calibration_alert(hass, {"calibrating_sensor": sensor, "notify_calibrating": False})
    hass.states.async_set(sensor, "on")
    await _yield()
    assert phone == []


async def test_calibration_alert_calibrating_off(hass: HomeAssistant, blueprint_dir) -> None:
    phone, _ = await _calibration_alert(hass, {"notify_calibrating": False})
    await _raise(hass, "BatteryCalibration")
    assert phone == []
