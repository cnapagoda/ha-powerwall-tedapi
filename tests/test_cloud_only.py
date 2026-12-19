"""2.10.0: cloud only. An entry without a local connection, for a Powerwall
Home Assistant can't reach on the network: the readings Tesla's cloud has,
and the settings, through a Tesla sign-in. Reconfigure adds a local
connection later, or stops using one; the entry and its entities stay."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tesla_tedapi import tesla_cloud
from custom_components.tesla_tedapi.cloud import backup_hours, outage_history
from custom_components.tesla_tedapi.const import DOMAIN
from custom_components.tesla_tedapi.diagnostics import async_get_config_entry_diagnostics
from custom_components.tesla_tedapi.flows import FLOWS

from .conftest import DIN, TESLEMETRY, FakePowerwall, cloud
from .test_fleet import _setup as _setup_fleet
from .test_storm import ACCOUNT, V1R, WIFI, _eid, _refresh, _setup

CLOUD = {"connection_mode": "cloud", "scan_interval": 30, **ACCOUNT}
FLOW_CLOUD = "custom_components.tesla_tedapi.config_flow.tesla_cloud"
SETUP = "custom_components.tesla_tedapi.async_setup_entry"
LIVE = {"response": {
    "solar_power": 1234.44, "battery_power": -500, "grid_power": 20.0, "load_power": 754.4,
    "percentage_charged": 61.23, "energy_left": 8300.0, "total_pack_energy": 13800.0,
    "grid_status": "Active", "island_status": "on_grid", "grid_services_power": 0, "generator_power": 0,
    "backup_capable": True}}


ENERGY = ("grid_energy_imported", "grid_energy_exported", "battery_energy_charged", "battery_energy_discharged",
          "solar_energy_produced", "home_energy_consumed")
# Tesla's calendar_history (kind energy): Wh per entry; lifetime answers one
# entry per year, day one for today.
YEAR = {"timestamp": "2025-01-01T00:00:00+10:30", "solar_energy_exported": 5_000_000,
        "grid_energy_imported": 2_000_000, "grid_energy_exported_from_solar": 1_500_000,
        "grid_energy_exported_from_battery": 500_000, "battery_energy_exported": 1_800_000,
        "battery_energy_imported_from_grid": 300_000, "battery_energy_imported_from_solar": 1_700_000,
        "consumer_energy_imported_from_grid": 1_700_000, "consumer_energy_imported_from_solar": 1_800_000,
        "consumer_energy_imported_from_battery": 1_300_000, "grid_services_energy_imported": 0,
        "grid_services_energy_exported": 0, "generator_energy_exported": 0}
TODAY = {**{k: (v // 1000 if isinstance(v, int) else v) for k, v in YEAR.items()},
         "timestamp": f"{datetime.now(UTC).date().isoformat()}T00:00:00+10:30"}
HISTORY = {"lifetime": [YEAR, {**YEAR, "timestamp": "2026-01-01T00:00:00+10:30"}], "day": [TODAY]}


def _live(self, force=False):
    return {"response": {**LIVE["response"], "timestamp": datetime.now(UTC).isoformat()}}


def _locals() -> list[FakePowerwall]:
    return [p for p in FakePowerwall.instances if p.mode == "local"]


def _keys(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """The unique id keys of the entry's entities."""
    return {e.unique_id.removeprefix(f"{DIN}_")
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}


# -- running -------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _cloud_history():
    """Tesla's energy history, as the cloud answers it for most sites."""
    FakePowerwall.history = HISTORY
    yield
    FakePowerwall.history = None


async def test_readings_and_settings_come_from_the_cloud(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.cloud_only and coordinator.connection_mode == "cloud"
    assert _locals() == []  # the gateway is never asked
    assert coordinator.connection_path == "cloud"

    solar = hass.states.get(_eid(hass, "sensor", "solar_power"))
    assert solar.state == "1234.4" and solar.attributes["source"] == "cloud"
    assert hass.states.get(_eid(hass, "sensor", "home_power")).state == "754.4"
    assert hass.states.get(_eid(hass, "sensor", "battery_charge_power")).state == "500.0"
    assert hass.states.get(_eid(hass, "sensor", "battery_level")).state == "61.2"
    assert hass.states.get(_eid(hass, "sensor", "battery_full_capacity")).state == "13.8"
    assert hass.states.get(_eid(hass, "sensor", "grid_status")).state == "up"
    assert hass.states.get(_eid(hass, "binary_sensor", "grid_connected")).state == "on"
    # The settings, and the cloud's own entities.
    assert hass.states.get(_eid(hass, "number", "backup_reserve")).state == "20.0"
    assert hass.states.get(_eid(hass, "select", "operation_mode")).state == "self_consumption"
    assert hass.states.get(_eid(hass, "switch", "grid_charging")).state == "off"
    assert hass.states.get(_eid(hass, "switch", "storm_watch")).state == "off"

    health = hass.states.get(_eid(hass, "sensor", "setup_health"))
    assert health.state == "ok" and health.attributes["checks"] == {"cloud_backup": True}

    # Nothing that needs the gateway: no alerts, packs, buttons, dispatch or
    # connection sensors. The energy comes from the cloud's history (2.11.0).
    keys = _keys(hass, entry)
    assert keys == {
        "solar_power", "battery_power", "grid_power", "home_power", "grid_import_power", "grid_export_power",
        "battery_discharge_power", "battery_charge_power", "battery_level", "battery_full_capacity",
        "battery_energy_remaining", "backup_time_remaining", "grid_status", "setup_health", "grid_connected",
        "storm_watch_active", "backup_capable", "backup_reserve", "operation_mode", "grid_export", "grid_charging",
        "storm_watch", "grid_services_active", "grid_services_power",
        *ENERGY, *(f"{key}_today" for key in ENERGY), *(f"flow_{name}" for name in FLOWS)}
    assert entry.runtime_data.dispatch is None and entry.runtime_data.off_grid is None
    # Backup time from the cloud's figures: the usable 7.61 kWh at 754.4 W.
    backup = hass.states.get(_eid(hass, "sensor", "backup_time_remaining"))
    assert backup.state == "10.09" and backup.attributes["source"] == "cloud"
    # Tesla's word for the grid connection comes along.
    assert hass.states.get(_eid(hass, "sensor", "grid_status")).attributes["island_status"] == "on_grid"


async def test_the_clouds_own_power_readings(hass: HomeAssistant, fake_powerwall, fleet,
                                             entity_registry_enabled_by_default) -> None:
    """2.11.0: grid services power (sites enrolled in grid services),
    generator power (once one has produced), and Tesla's island status."""
    stamp = datetime.now(UTC).isoformat()
    fleet.info["components"]["grid_services_enabled"] = True
    fleet.live = {"solar_power": 0.0, "load_power": 900.0, "percentage_charged": 40.0, "timestamp": stamp,
                  "island_status": "off_grid_unintentional", "grid_services_power": -1500.0, "generator_power": 0}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert hass.states.get(_eid(hass, "sensor", "grid_services_power")).state == "-1500.0"
    assert _eid(hass, "sensor", "generator_power") is None  # never produced
    assert _eid(hass, "sensor", "backup_time_remaining") is None  # no energy_left for this site
    grid = hass.states.get(_eid(hass, "sensor", "grid_status"))
    assert grid.state == "down" and grid.attributes["island_status"] == "off_grid_unintentional"
    connected = hass.states.get(_eid(hass, "binary_sensor", "grid_connected"))
    assert connected.state == "off" and connected.attributes["island_status"] == "off_grid_unintentional"

    # A generator starts: its sensor is made and stays.
    fleet.live = {**fleet.live, "generator_power": 2500.0, "timestamp": datetime.now(UTC).isoformat()}
    for backend in entry.runtime_data.coordinator.backends:
        backend.live = None
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "generator_power")).state == "2500.0"
    fleet.live = {**fleet.live, "generator_power": 0}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, "sensor", "generator_power")).state == "0.0"


async def test_capacity_sensors_wait_for_teslas_figures(hass: HomeAssistant, fake_powerwall) -> None:
    """Tesla's live status has no capacity figures for some sites (seen on a
    Powerwall 3, Owner API and Fleet API alike): the two capacity sensors are
    made once it has, not left unavailable for good, and then they stay."""
    capacity = {"battery_full_capacity", "battery_energy_remaining"}
    bare = {k: v for k, v in LIVE["response"].items() if k not in ("energy_left", "total_pack_energy")}

    def _bare(self, force=False):
        return {"response": {**bare, "timestamp": datetime.now(UTC).isoformat()}}

    with patch.object(FakePowerwall, "_site_power", _bare):
        entry = await _setup(hass, CLOUD)
    assert not capacity & _keys(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "battery_level")).state == "61.2"

    # The figures arrive: the sensors are made, without a reload.
    coordinator = entry.runtime_data.coordinator
    for backend in coordinator.backends:
        backend.live = None
    # (The fake's client took its live status function when it was made.)
    with patch.object(cloud(fake_powerwall).client, "get_site_power", lambda: _live(None)):
        await _refresh(hass, entry)
    assert capacity <= _keys(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "battery_full_capacity")).state == "13.8"
    assert hass.states.get(_eid(hass, "sensor", "battery_energy_remaining")).state == "8.3"

    # Set up before: kept over a restart whose first reading has none.
    with patch.object(FakePowerwall, "_site_power", _bare):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert capacity <= _keys(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "battery_full_capacity")).state == "unavailable"


async def test_energy_comes_from_the_clouds_history(hass: HomeAssistant, fake_powerwall,
                                                    entity_registry_enabled_by_default) -> None:
    """2.11.0: the lifetime counters, today's energy and the flows from
    Tesla's calendar history, under the local sensors' keys."""
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.cloud_energy and coordinator.data["energy_source"] == "cloud"
    lifetime = hass.states.get(_eid(hass, "sensor", "grid_energy_exported"))
    assert lifetime.state == "4000.0"  # two years of 1.5 + 0.5 MWh, in kWh
    assert lifetime.attributes["source"] == "cloud" and lifetime.attributes["state_class"] == "total_increasing"
    assert lifetime.attributes["last_updated"] == coordinator.data["energy_updated"]
    assert hass.states.get(_eid(hass, "sensor", "solar_energy_produced")).state == "10000.0"
    assert hass.states.get(_eid(hass, "sensor", "home_energy_consumed")).state == "9600.0"
    assert hass.states.get(_eid(hass, "sensor", "battery_energy_charged")).state == "4000.0"
    # Today's, with the day Tesla's entry is for.
    today = hass.states.get(_eid(hass, "sensor", "solar_energy_produced_today"))
    assert today.state == "5.0" and today.attributes["last_reset"].startswith(datetime.now(UTC).date().isoformat())
    assert coordinator.data["energy_day"] == datetime.now(UTC).date()
    # The flows: Tesla's own attribution.
    assert hass.states.get(_eid(hass, "sensor", "flow_solar_to_battery")).state == "3400.0"
    assert hass.states.get(_eid(hass, "sensor", "flow_grid_to_home")).state == "3400.0"
    # No grid services or generator energy: no sensors for them.
    assert _eid(hass, "sensor", "grid_services_energy_imported") is None
    assert _eid(hass, "sensor", "generator_energy_produced") is None
    # Read every 5 minutes, not every poll.
    reads = len(cloud(fake_powerwall).history_reads)
    await _refresh(hass, entry)
    assert len(cloud(fake_powerwall).history_reads) == reads


async def test_the_clouds_own_energy_appears_when_counted(hass: HomeAssistant, fake_powerwall) -> None:
    """Grid services and generator energy: sensors once Tesla has counted
    some, kept over a restart."""
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    coordinator = entry.runtime_data.coordinator
    # Counted today: the lifetime counters grow by the day's totals.
    FakePowerwall.history = {**HISTORY, "day": [{**TODAY, "grid_services_energy_exported": 12_500,
                                                 "generator_energy_exported": 2_000}]}
    for backend in coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "grid_services_energy_exported")).state == "12.5"
    assert hass.states.get(_eid(hass, "sensor", "generator_energy_produced")).state == "2.0"
    assert _eid(hass, "sensor", "grid_services_energy_imported") is None

    FakePowerwall.history = HISTORY  # counted before: the sensors stay, and never go back
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, "sensor", "generator_energy_produced")).state == "2.0"


async def test_energy_keeps_the_last_totals_while_the_cloud_has_none(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    coordinator = entry.runtime_data.coordinator
    FakePowerwall.history = None
    for backend in coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4000.0"
    assert coordinator.data["energy_source"] == "cloud"


def test_history_totals_and_day() -> None:
    from aiopytedapi.cloud import SiteHistory

    from custom_components.tesla_tedapi.cloud import energy_history, history_day, history_totals

    def history(kind, *entries):
        return SiteHistory(kind, "day", "UTC", tuple(entries), {"time_series": list(entries)})

    assert history_day(None) is None and history_day(history("energy")) is None
    assert history_day(history("energy", {"timestamp": "2026-12-14T00:00:00Z"})).isoformat() == "2026-12-14"
    assert history_totals(None)["grid_energy_imported"] == 0.0
    assert history_totals(history("power", YEAR))["grid_energy_imported"] == 0.0  # not an energy history
    lifetime = history_totals(history("energy", YEAR,
                                      {"grid_energy_imported": "x", "generator_energy_exported": 1234.4}))
    assert lifetime["generator_energy_produced"] == 1.234  # the cloud's name, the sensor's key, 3 decimals
    totals = energy_history(None, {}, lifetime)
    assert totals["energy"]["grid_energy_imported"] == 2000.0 and totals["energy"]["solar_energy_produced"] == 5000.0
    assert totals["energy"]["generator_energy_produced"] == 1.234
    assert totals["energy_today"]["grid_energy_imported"] == 0.0 and totals["energy_day"] is None
    assert totals["flows"]["battery_to_grid"] == 500.0


async def test_a_failing_backup_is_not_asked_for_history(hass: HomeAssistant, fake_powerwall) -> None:
    from custom_components.tesla_tedapi.const import CLOUD_AUTH_FAILURES

    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    coordinator = entry.runtime_data.coordinator
    reads = len(cloud(fake_powerwall).history_reads)
    for backend in coordinator.backends:
        backend.history = None
        backend.failures = CLOUD_AUTH_FAILURES
    await _refresh(hass, entry)
    assert len(cloud(fake_powerwall).history_reads) == reads  # the last totals stay
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4000.0"


async def test_no_history_at_all_makes_no_energy_values(hass: HomeAssistant, fake_powerwall) -> None:
    """A site Tesla keeps no history for: the sensors exist and stay unknown."""
    FakePowerwall.history = None
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    assert "energy_source" not in entry.runtime_data.coordinator.data
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "unavailable"


async def test_energy_through_a_fleet_api_sign_in(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    fleet.info["installation_time_zone"] = "Australia/Adelaide"
    fleet.history = HISTORY
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_imported")).state == "4000.0"
    coordinator = entry.runtime_data.coordinator
    assert coordinator.data["energy_backend"] == "tesla_fleet"
    history = [path for method, path, _ in fleet.calls if "calendar_history" in path and "kind=backup" not in path]
    assert history and all("kind=energy" in p and "time_zone=Australia%2FAdelaide" in p for p in history)
    assert {p.split("period=")[1].split("&")[0] for p in history} == {"day", "lifetime"}

    # After midnight: the finished day is read within its own bounds.
    yesterday = coordinator.cloud_counters.day - timedelta(days=1)
    coordinator.cloud_counters.day = yesterday
    fleet.history = {**HISTORY, yesterday.isoformat(): [TODAY]}
    fleet.calls.clear()
    for backend in coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    days = [path for method, path, _ in fleet.calls if "start_date=" in path]
    assert len(days) == 1 and f"start_date={yesterday.isoformat()}T00%3A00%3A00%2B10%3A30" in days[0]
    assert "end_date=" in days[0] and "period=day" in days[0]
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_imported")).state == "4002.0"


async def test_the_counters_grow_by_the_day_totals(hass: HomeAssistant, fake_powerwall, hass_storage) -> None:
    """2.12.0: Tesla's lifetime history nets energy that went both ways in
    each 4-hour entry, so it starts the counters only; then each finished
    day's own total is added, read again after midnight."""
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    coordinator = entry.runtime_data.coordinator
    reads = cloud(fake_powerwall).history_reads
    assert reads.count("lifetime") == 1
    # Started from the lifetime history (4000 kWh, today's 2 kWh included).
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4000.0"
    today = coordinator.cloud_counters.day
    assert coordinator.cloud_counters.base["grid_energy_exported"] == 3998.0

    # Later reads ask for today's history only.
    for backend in coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    assert reads.count("lifetime") == 1 and reads[-1] == "day"

    # The day last seen was yesterday: its own total (2 kWh) is added.
    yesterday = today - timedelta(days=1)
    coordinator.cloud_counters.day = yesterday
    FakePowerwall.history = {**HISTORY, yesterday.isoformat(): [TODAY]}
    for backend in coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    assert reads[-1] == yesterday.isoformat() and reads.count("lifetime") == 1
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4002.0"
    assert coordinator.data["energy_today"]["grid_energy_exported"] == 2.0
    await coordinator.async_save_state()
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["cloud_energy"]
    assert saved["day"] == today.isoformat() and saved["last"]["grid_energy_exported"] == 4002.0

    # A finished day that can't be read: its last totals stand in.
    coordinator.cloud_counters.day = yesterday
    FakePowerwall.history = HISTORY
    for backend in coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    assert reads[-1] == yesterday.isoformat() and reads.count("lifetime") == 1
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4004.0"

    # A restart continues from the saved counters.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4004.0"
    assert reads.count("lifetime") == 1

    # No entry yet today (just after midnight): the counters stay.
    FakePowerwall.history = {**HISTORY, "day": [{"timestamp": None}]}
    for backend in entry.runtime_data.coordinator.backends:
        backend.history = None
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_exported")).state == "4004.0"


# -- 2.12.0: Tesla's own backup time and its backup history (the outages) -------


def _backup_history() -> tuple[dict, datetime]:
    """Tesla's backup history: one event today (a 94.6 s run, in
    milliseconds), one 40 days ago, and entries that can't be read."""
    today = dt_util.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return {"events": [{"timestamp": today.isoformat(), "duration": 94600},
                       {"timestamp": (today - timedelta(days=40)).isoformat(), "duration": 134626},
                       {"timestamp": "soon", "duration": 5}, {"timestamp": today.isoformat(), "duration": None},
                       {"timestamp": "2026-01-01T00:00:00", "duration": 5}, "junk"],
            "events_count": 2, "total_events": 7}, today


def _outage_states(hass: HomeAssistant) -> dict[str, str]:
    return {key: hass.states.get(_eid(hass, "sensor", key)).state for key in (
        "last_grid_outage_duration", "grid_outages_month", "grid_outage_time_month")}


async def test_backup_time_and_outages_from_tesla(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.backup_time = {"time_remaining_hours": 61.62571359061257}
    FakePowerwall.backup_history, today = _backup_history()
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
        backup = hass.states.get(_eid(hass, "sensor", "backup_time_remaining"))
        assert backup.state == "61.63" and backup.attributes["basis"] == "tesla"
        last = hass.states.get(_eid(hass, "sensor", "last_grid_outage"))
        assert dt_util.parse_datetime(last.state) == today
        assert dt_util.parse_datetime(last.attributes["ended"]) == today + timedelta(seconds=94.6)
        assert last.attributes["ongoing"] is False and last.attributes["source"] == "cloud"
        assert _outage_states(hass) == {"last_grid_outage_duration": "1.6", "grid_outages_month": "1",
                                        "grid_outage_time_month": "1.6"}
        assert entry.runtime_data.coordinator.data["outages"]["total_count"] == 7
        requests = list(FakePowerwall.cloud_requests)
        # (and the VPP programs, once: refused here, so not asked again)
        assert requests == ["GET api/1/energy_sites/42/backup_time_remaining", "history backup month",
                            "GET api/1/energy_sites/42/programs"]

        # Not read again at every poll: 5 minutes, and an hour.
        await _refresh(hass, entry)
        assert FakePowerwall.cloud_requests == requests

        # Tesla gives neither any more: our own figure is shown, and the
        # outages stay as last read.
        FakePowerwall.backup_time = FakePowerwall.backup_history = None
        for backend in entry.runtime_data.coordinator.backends:
            backend.backup_time = backend.outages = None
        await _refresh(hass, entry)
        assert len(FakePowerwall.cloud_requests) == 5
        backup = hass.states.get(_eid(hass, "sensor", "backup_time_remaining"))
        assert backup.state != "61.63" and "basis" not in backup.attributes
        assert _outage_states(hass)["grid_outages_month"] == "1"

        # A failing backup isn't asked.
        for backend in entry.runtime_data.coordinator.backends:
            backend.backup_time = backend.outages = None
            backend.failures = 10
        await _refresh(hass, entry)
        coordinator = entry.runtime_data.coordinator
        assert await hass.async_add_executor_job(coordinator._cloud_backup_time) is None
        assert len(FakePowerwall.cloud_requests) == 5


async def test_no_backup_history_makes_no_outage_sensors(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    assert _eid(hass, "sensor", "last_grid_outage") is None
    assert entry.runtime_data.coordinator.data["outages"]["last_start"] is None
    assert "basis" not in hass.states.get(_eid(hass, "sensor", "backup_time_remaining")).attributes


async def test_a_local_entry_never_asks_tesla_for_them(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.backup_time = {"time_remaining_hours": 10}
    FakePowerwall.backup_history, _ = _backup_history()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    await _refresh(hass, entry)
    # Only the VPP programs (#62; refused here, so asked once).
    assert FakePowerwall.cloud_requests == ["GET api/1/energy_sites/42/programs"]
    assert "source" not in hass.states.get(_eid(hass, "sensor", "last_grid_outage")).attributes


async def test_backup_time_and_outages_through_a_fleet_api_sign_in(hass: HomeAssistant, fake_powerwall,
                                                                   fleet) -> None:
    fleet.info["installation_time_zone"] = "Australia/Adelaide"
    fleet.live = {"solar_power": 0.0, "load_power": 900.0, "percentage_charged": 40.0,
                  "timestamp": datetime.now(UTC).isoformat(), "island_status": "on_grid"}
    fleet.backup_time = {"time_remaining_hours": 151.27915471375368}
    fleet.backup_history, today = _backup_history()
    await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    backup = hass.states.get(_eid(hass, "sensor", "backup_time_remaining"))
    assert backup.state == "151.28" and backup.attributes["basis"] == "tesla"
    assert dt_util.parse_datetime(hass.states.get(_eid(hass, "sensor", "last_grid_outage")).state) == today
    assert _outage_states(hass)["grid_outage_time_month"] == "1.6"
    paths = [path for method, path, _ in fleet.calls if method == "GET"]
    assert sum(path.endswith("/backup_time_remaining") for path in paths) == 1
    history = [path for path in paths if "kind=backup" in path]
    assert history == ["api/1/energy_sites/42/calendar_history?kind=backup&period=month"
                       "&time_zone=Australia%2FAdelaide"]


def test_backup_hours_and_outage_history() -> None:
    now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    assert backup_hours({"time_remaining_hours": 42}) == 42.0
    for answer in (None, {}, {"time_remaining_hours": None}, {"time_remaining_hours": True},
                   {"time_remaining_hours": -1}, "junk"):
        assert backup_hours(answer) is None
    for answer in (None, {}, {"events": None}, "junk"):
        assert outage_history(answer, now) is None
    none = outage_history({"events": []}, now)
    assert none["last_start"] is None and none["last_end"] is None and none["last_duration"] is None
    assert (none["month_count"], none["month_seconds"], none["total_count"], none["ongoing"]) == (0, 0, 0, False)
    # Without total_events, the events read are the count.
    two = outage_history({"events": [{"timestamp": "2026-12-13T12:05:15+10:30", "duration": 94600},
                                     {"timestamp": "2026-12-01T08:33:50+10:30", "duration": 134626}]}, now)
    assert two["total_count"] == 2 and two["last_duration"] == 94.6
    assert two["last_start"] == datetime(2026, 12, 13, 1, 35, 15, tzinfo=UTC)


async def test_the_site_infos_extras(hass: HomeAssistant, fake_powerwall, fleet,
                                     entity_registry_enabled_by_default) -> None:
    """2.11.0, cloud only: firmware version, site limits (read-only), the
    rated capacity standing in for Tesla's figures, and three states."""
    stamp = datetime.now(UTC).isoformat()
    fleet.info.update({"version": "26.42.2 1a2b3c4d", "nameplate_energy": 27000, "nameplate_power": 11500,
                       "vpp_backup_reserve_percent": 20, "max_site_meter_power_ac": 10, "min_site_meter_power_ac": -5,
                       "installation_time_zone": "Australia/Adelaide"})
    fleet.info["components"]["permission_to_export"] = True
    fleet.live = {"solar_power": 0.0, "load_power": 900.0, "percentage_charged": 40.0, "timestamp": stamp,
                  "island_status": "on_grid", "backup_capable": True}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    coordinator = entry.runtime_data.coordinator
    assert coordinator.firmware_version == "26.42.2 1a2b3c4d"
    firmware = hass.states.get(_eid(hass, "sensor", "firmware_version"))
    assert firmware.state == "26.42.2" and firmware.attributes["source"] == "cloud"
    assert firmware.attributes["last_updated"] == coordinator.data["extras_updated"]
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, DIN)})
    assert device.sw_version == "26.42.2"
    # The capacity from the rated 27 kWh and the 40 % level.
    full = hass.states.get(_eid(hass, "sensor", "battery_full_capacity"))
    assert full.state == "27.0" and full.attributes["basis"] == "nameplate" and full.attributes["source"] == "cloud"
    remaining = hass.states.get(_eid(hass, "sensor", "battery_energy_remaining"))
    assert remaining.state == "11.61" and remaining.attributes["usable_kwh"] == 10.26
    assert hass.states.get(_eid(hass, "sensor", "backup_time_remaining")).state == "11.4"
    # The site limits, read-only: no number entities.
    export = hass.states.get(_eid(hass, "sensor", "site_export_limit"))
    assert export.state == "5" and export.attributes["source"] == "cloud" and export.attributes["limited"]
    assert hass.states.get(_eid(hass, "sensor", "site_import_limit")).state == "10"
    assert _eid(hass, "number", "site_export_limit") is None
    # The states the Tesla app shows.
    assert hass.states.get(_eid(hass, "sensor", "vpp_backup_reserve")).state == "20"
    assert hass.states.get(_eid(hass, "binary_sensor", "backup_capable")).state == "on"
    pto = hass.states.get(_eid(hass, "binary_sensor", "permission_to_operate"))
    assert pto.state == "on" and pto.attributes["cloud_backend"] == "tesla_fleet"

    # Tesla's own capacity figures, once given, take over from the estimate.
    fleet.live = {**fleet.live, "energy_left": 9000.0, "total_pack_energy": 26000.0,
                  "timestamp": datetime.now(UTC).isoformat()}
    for backend in coordinator.backends:
        backend.live = None
    await _refresh(hass, entry)
    full = hass.states.get(_eid(hass, "sensor", "battery_full_capacity"))
    assert full.state == "26.0" and "basis" not in full.attributes


async def test_fleet_api_live_status_every_minute(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    """2.12.0: the live status is read every minute through the Fleet API,
    Teslemetry and the user's own app alike (Tesla doesn't charge for it);
    the rate-limited Owner API every 5 minutes."""
    fleet.live = {"island_status": "on_grid", "percentage_charged": 40.0, "timestamp": datetime.now(UTC).isoformat()}
    teslemetry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert [b.live_seconds for b in teslemetry.runtime_data.coordinator.backends] == [60]
    await hass.config_entries.async_unload(teslemetry.entry_id)
    own_app = {"fleet_provider": "tesla_fleet", "fleet_site_id": 42, "auth_implementation": "tesla_tedapi_x",
               "fleet_server": "https://fleet-api.prd.na.vn.cloud.tesla.com", "token": {"access_token": "x"}}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **own_app})
    assert [b.live_seconds for b in entry.runtime_data.coordinator.backends] == [60]
    assert hass.states.get(_eid(hass, "sensor", "grid_status")).state == "up"
    with patch.object(FakePowerwall, "_site_power", _live):
        both = await _setup_fleet(hass, {**CLOUD, **own_app}, "owner_then_fleet")
    assert [b.live_seconds for b in both.runtime_data.coordinator.backends] == [300, 60]


# -- the cloud relay (item 10) ---------------------------------------------------

RELAY = {**CLOUD, "rsa_key_path": "/tmp/key.pem"}


async def test_cloud_relay_reads_the_gateway_through_tesla(hass: HomeAssistant, fake_powerwall,
                                                            entity_registry_enabled_by_default) -> None:
    """2.11.0: cloud only with a registered key and the option on: the signed
    connection's requests go through Tesla's cloud (aiopytedapi's relay), so
    the entry has the gateway's own entities, read-only, every 5 minutes."""
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, RELAY, {"cloud_relay": True})
    coordinator = entry.runtime_data.coordinator
    assert coordinator.cloud_only and coordinator.relay and coordinator.gateway_readings
    assert coordinator.update_interval.total_seconds() == 300  # never faster through Tesla
    relays = _locals()
    assert len(relays) == 1
    relay = relays[0].kwargs
    assert relay["relay"][1] == 42 and relay["din"] == DIN and relay["customer_login"] is False
    from aiopytedapi.cloud import OwnerApi

    assert isinstance(relay["relay"][0], OwnerApi)  # the cloud backup's own client carries the requests
    assert coordinator.data["local_ok"] and coordinator.data["relay"] and coordinator.connection_path == "relay"
    assert hass.states.get(_eid(hass, "sensor", "connection_path")).state == "relay"
    # The gateway's own readings and entities, none marked as cloud.
    solar = hass.states.get(_eid(hass, "sensor", "solar_power"))
    assert solar.state == "3000.0" and "source" not in solar.attributes
    assert hass.states.get(_eid(hass, "sensor", "grid_status")).state == "up"
    assert hass.states.get(_eid(hass, "sensor", "alerts")).state == "1"
    assert hass.states.get(_eid(hass, "binary_sensor", "alert_problem")).state == "off"
    assert hass.states.get(_eid(hass, "sensor", "firmware_version")).attributes.get("source") is None
    assert hass.states.get(_eid(hass, "event", "alert_event")) is not None
    # The energy still comes from Tesla's history (no classic API through the relay).
    assert not coordinator.counters_supported and coordinator.cloud_energy
    assert hass.states.get(_eid(hass, "sensor", "grid_energy_imported")).attributes["source"] == "cloud"
    assert hass.states.get(_eid(hass, "sensor", "flow_solar_to_home")).attributes["source"] == "cloud"
    assert _eid(hass, "sensor", "grid_counter_check") is None
    # Read-only: no commands, no restore; settings go through the cloud backup.
    assert _eid(hass, "button", "stop_dispatch") is None and entry.runtime_data.dispatch is None
    await hass.services.async_call("number", "set_value", {
        "entity_id": _eid(hass, "number", "backup_reserve"), "value": 35}, blocking=True)
    await hass.async_block_till_done()
    assert ("reserve", 35) in cloud(fake_powerwall).writes and relays[0].writes == []
    FakePowerwall.export_rule = None
    await _refresh(hass, entry)
    assert relays[0].writes == []  # a dropped setting isn't written back through Tesla
    health = hass.states.get(_eid(hass, "sensor", "setup_health"))
    assert health.attributes["checks"] == {"gateway_reachable": True, "cloud_backup": True}
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["cloud_relay"] is True and diagnostics["connection_path"] == "relay"


def test_relay_powerwall_is_the_library_facade_over_the_relay() -> None:
    """The real constructor (the fixture patches it and the library's
    Powerwall, so client.py is loaded afresh): aiopytedapi's
    Powerwall.from_transport over its cloud relay, read-only, our DIN."""
    import importlib.util

    from aiopytedapi import Powerwall, RsaKey
    from aiopytedapi.cloud import CloudRelayTransport

    from custom_components.tesla_tedapi import client as patched

    spec = importlib.util.spec_from_file_location("custom_components.tesla_tedapi.client_unpatched", patched.__file__)
    client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(client)
    pw = client.relay_powerwall(object(), 42, RsaKey.generate(2048), din=DIN, cache_seconds=7)
    assert isinstance(pw, Powerwall) and pw.tedapi_mode == "v1r"
    assert isinstance(pw.client.transport, CloudRelayTransport) and pw.client.transport.host == "cloud"


async def test_cloud_relay_falls_back_to_the_cloud(hass: HomeAssistant, fake_powerwall) -> None:
    """Tesla can't reach the gateway: the cloud-only readings stand in."""
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, RELAY, {"cloud_relay": True})
        coordinator = entry.runtime_data.coordinator
        with patch.object(FakePowerwall, "power", lambda self: (_ for _ in ()).throw(ConnectionError("no answer"))):
            await _refresh(hass, entry)
        assert coordinator.last_update_success and not coordinator.data["local_ok"]
        assert coordinator.connection_path == "cloud"
        solar = hass.states.get(_eid(hass, "sensor", "solar_power"))
        assert solar.state == "1234.4" and solar.attributes["source"] == "cloud"
        assert hass.states.get(_eid(hass, "sensor", "alerts")).state == "unavailable"
        assert hass.states.get(_eid(hass, "sensor", "setup_health")).attributes["checks"]["gateway_reachable"] is False
        # Back: the gateway's readings again.
        await _refresh(hass, entry)
        assert coordinator.connection_path == "relay"
        assert hass.states.get(_eid(hass, "sensor", "solar_power")).state == "3000.0"


async def test_cloud_relay_needs_the_key_and_the_option(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD, {"cloud_relay": True})  # no key: the option does nothing
        assert not entry.runtime_data.coordinator.relay and _locals() == []
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
        assert "cloud_relay" not in {str(k) for k in result["data_schema"].schema["advanced"].schema.schema}
        await hass.config_entries.async_unload(entry.entry_id)

        entry = await _setup(hass, RELAY)  # a key, the option off
        assert not entry.runtime_data.coordinator.relay and _locals() == []
        assert entry.runtime_data.coordinator.update_interval.total_seconds() == 30
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
        assert "cloud_relay" in {str(k) for k in result["data_schema"].schema["advanced"].schema.schema}


async def test_cloud_relay_through_the_fleet_api(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    from custom_components.tesla_tedapi.fleet import RelayCloudApi

    fleet.live = {"island_status": "on_grid", "timestamp": datetime.now(UTC).isoformat()}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, "rsa_key_path": "/tmp/key.pem",
                                      **TESLEMETRY}, options={"cloud_relay": True})
    assert entry.runtime_data.coordinator.connection_path == "relay"
    api, site_id = _locals()[0].kwargs["relay"]
    assert site_id == 42 and isinstance(api, RelayCloudApi)
    # aiopytedapi's CloudApi face on our Fleet API client.
    assert await api.request("GET", "api/1/x", params={"kind": "energy", "n": 1}) == {
        "response": {"code": 201, "message": "Updated"}}
    assert fleet.calls[-1][:2] == ("GET", "api/1/x?kind=energy&n=1")
    assert await api.request("POST", "api/1/y", json={"a": 1}) and fleet.calls[-1] == ("POST", "api/1/y", {"a": 1})
    assert await api.products() == fleet.sites


def test_nameplate_readings_and_permission() -> None:
    from custom_components.tesla_tedapi.cloud import _permission, nameplate_readings

    assert nameplate_readings({"battery_level": 50}, None) == {}
    assert nameplate_readings({"battery_level": 50}, -1) == {}
    assert nameplate_readings({}, 13500) == {"battery_full_kwh": 13.5}
    assert nameplate_readings({"battery_level": 40, "home_power": 0}, 27000) == {
        "battery_full_kwh": 27.0, "battery_usable_kwh": 10.26, "battery_remaining_kwh": 11.61}
    assert _permission({}, {}) is None
    assert _permission({"pto": False}, {"permission_to_export": True}) is True  # the export key is checked first
    assert _permission({}, {"pto": "yes"}) is None  # not a bool: not reported


async def test_settings_are_changed_through_the_cloud(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
        await hass.services.async_call("number", "set_value", {
            "entity_id": _eid(hass, "number", "backup_reserve"), "value": 35}, blocking=True)
        await hass.async_block_till_done()
    assert ("reserve", 35) in cloud(fake_powerwall).writes
    assert _locals() == []
    assert entry.runtime_data.coordinator.data["control_source"] == "cloud"


async def test_local_actions_say_what_they_need(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
    for action, data, key in (("go_off_grid", {"confirm": True}, "off_grid_needs_v1r"),
                              ("start_max_backup", {"duration_minutes": 60}, "max_backup_needs_v1r"),
                              ("set_site_limit", {"direction": "export", "limit_kw": 5, "confirm": True},
                               "command_needs_v1r")):
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(DOMAIN, action, data, blocking=True)
        assert err.value.translation_key == key, action
    assert _locals() == [] and cloud(fake_powerwall).writes == []
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["connection_mode"] == "cloud" and diagnostics["connection_path"] == "cloud"
    assert DIN not in str(diagnostics)


async def test_through_a_fleet_api_sign_in(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    stamp = datetime.now(UTC).isoformat()
    fleet.live = {"solar_power": 900.0, "percentage_charged": 40.0, "island_status": "on_grid", "timestamp": stamp}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert _locals() == []
    assert entry.runtime_data.coordinator.data["control_backend"] == "tesla_fleet"
    assert hass.states.get(_eid(hass, "sensor", "solar_power")).state == "900.0"
    assert hass.states.get(_eid(hass, "sensor", "battery_level")).state == "40.0"
    assert hass.states.get(_eid(hass, "sensor", "grid_status")).state == "up"


async def test_the_cloud_not_answering_fails_the_update(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
        FakePowerwall.cloud_reads_fail = True
        try:
            for backend in entry.runtime_data.coordinator.backends:
                backend.cache = None
            await _refresh(hass, entry)
            coordinator = entry.runtime_data.coordinator
            assert not coordinator.last_update_success and coordinator.connection_path == "none"
            assert hass.states.get(_eid(hass, "sensor", "solar_power")).state == "unavailable"
        finally:
            FakePowerwall.cloud_reads_fail = False


async def test_no_cloud_backup_means_not_ready(hass: HomeAssistant, fake_powerwall) -> None:
    """The sign-in went (an entry edited by hand): nothing to read from."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data={"connection_mode": "cloud"}, minor_version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY and _locals() == []


# -- setting up ----------------------------------------------------------------


def _signed_in(sites: list[tesla_cloud.EnergySite]):
    login = tesla_cloud.LoginStart("https://auth.tesla.com/x", "verifier", "state1")
    return (
        patch(f"{FLOW_CLOUD}.start_login", return_value=login),
        patch(f"{FLOW_CLOUD}.exchange_code", return_value={"access_token": "at", "refresh_token": "rt"}),
        patch(f"{FLOW_CLOUD}.token_email", return_value="owner@example.com"),
        patch(f"{FLOW_CLOUD}.energy_sites", return_value=sites),
        patch(f"{FLOW_CLOUD}.save_token"),
        patch(f"{FLOW_CLOUD}.save_site"),
        patch(SETUP, return_value=True),
    )


async def _cloud_only(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["menu_options"] == ["gateway", "scan", "cloud_only"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "cloud_only"})
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "cloud_only"
    assert result["menu_options"] == ["login", "fleet_oauth", "teslemetry"]
    return result


async def _log_in(hass: HomeAssistant, result: dict) -> dict:
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "login"})
    assert result["step_id"] == "login"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"callback": "tesla://auth/callback?code=abc&state=state1"})


async def test_setup_with_a_tesla_account(hass: HomeAssistant) -> None:
    patches = _signed_in([tesla_cloud.EnergySite(42, DIN, "Home")])
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        result = await _log_in(hass, await _cloud_only(hass))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"Powerwall {DIN} (cloud)"
    assert result["result"].unique_id == DIN  # the id a local connection gives too
    assert result["data"] == {"connection_mode": "cloud", "scan_interval": 30, "owners_email": "owner@example.com",
                              "owners_authpath": hass.config.path("tesla_tedapi"), "site_id": 42}
    assert result["options"] == {"unit_devices": True}  # the 2.11.0 default for new entries


async def test_setup_asks_which_site(hass: HomeAssistant) -> None:
    patches = _signed_in([tesla_cloud.EnergySite(7, "OTHER-DIN", "Cabin"), tesla_cloud.EnergySite(42, DIN, "Home")])
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        result = await _log_in(hass, await _cloud_only(hass))
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "site"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"site": "7"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "OTHER-DIN" and result["data"]["site_id"] == 7


async def test_setup_needs_the_gateway_id(hass: HomeAssistant) -> None:
    patches = _signed_in([tesla_cloud.EnergySite(42, "", "Home")])
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        result = await _log_in(hass, await _cloud_only(hass))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "cloud_no_gateway_id"


async def test_setup_refuses_a_powerwall_already_set_up(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=V1R).add_to_hass(hass)
    patches = _signed_in([tesla_cloud.EnergySite(42, DIN, "Home")])
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
        result = await _log_in(hass, await _cloud_only(hass))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_setup_with_teslemetry(hass: HomeAssistant, fleet) -> None:
    with patch(SETUP, return_value=True):
        result = await _cloud_only(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "teslemetry"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"access_token": "tm-token"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == DIN
    assert result["data"]["connection_mode"] == "cloud" and result["data"]["fleet_site_id"] == 42
    assert result["data"]["fleet_provider"] == "teslemetry" and "host" not in result["data"]
    # The sign-in is what it runs on.
    assert result["options"] == {"cloud_backends": "tesla_fleet", "unit_devices": True}


# -- Reconfigure ---------------------------------------------------------------


async def test_reconfigure_stops_using_the_local_connection(hass: HomeAssistant, fake_powerwall) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, {**V1R, **ACCOUNT})
        entity_ids = {key: _eid(hass, "sensor", key) for key in ("solar_power", "battery_level")}
        result = await entry.start_reconfigure_flow(hass)
        assert "cloud_only" in result["data_schema"].schema
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {
            "host": "192.168.1.50", "gw_pwd": "ABCDE12345", "cloud_only": True})
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
    # Nothing is forgotten: Reconfigure brings the local connection back.
    assert entry.data == {**V1R, **ACCOUNT, "connection_mode": "cloud"}
    coordinator = entry.runtime_data.coordinator
    assert coordinator.cloud_only and coordinator.data["readings_source"] == "cloud"
    assert {key: _eid(hass, "sensor", key) for key in entity_ids} == entity_ids
    assert hass.states.get(entity_ids["solar_power"]).state == "1234.4"


async def test_reconfigure_not_while_off_grid(hass: HomeAssistant, fake_powerwall) -> None:
    """Only the local connection can reconnect the house."""
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    await hass.services.async_call(DOMAIN, "go_off_grid", {"confirm": True, "duration_minutes": 30}, blocking=True)
    await hass.async_block_till_done()
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {
        "host": "192.168.1.50", "gw_pwd": "ABCDE12345", "cloud_only": True})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "cloud_only_off_grid"}
    assert entry.data["connection_mode"] == "v1r"


async def test_reconfigure_offers_it_only_with_a_cloud_backup(hass: HomeAssistant, fake_powerwall) -> None:
    for data, options in ((V1R, {}), ({**V1R, **ACCOUNT}, {"cloud_backends": "none"}), (CLOUD, {})):
        entry = MockConfigEntry(domain=DOMAIN, unique_id=f"din-{len(hass.config_entries.async_entries(DOMAIN))}",
                                data=data, options=options, minor_version=2)
        entry.add_to_hass(hass)
        result = await entry.start_reconfigure_flow(hass)
        assert "cloud_only" not in result["data_schema"].schema, (data, options)
        hass.config_entries.flow.async_abort(result["flow_id"])


async def test_reconfigure_adds_a_local_connection(hass: HomeAssistant, fake_gateway) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, data=CLOUD, minor_version=2)
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": WIFI["host"], "gw_pwd": WIFI["gw_pwd"]})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data["connection_mode"] == "wifi" and entry.data["host"] == WIFI["host"]
    assert entry.data["owners_email"] == ACCOUNT["owners_email"]  # the sign-in stays, as the cloud backup


async def test_reauth_is_a_fleet_api_sign_in(hass: HomeAssistant) -> None:
    """Home Assistant asks when Tesla refuses the refresh token: a cloud-only
    entry has no password or key to offer instead."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DIN, minor_version=2,
                            data={"connection_mode": "cloud", **TESLEMETRY}, options={"cloud_backends": "tesla_fleet"})
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "fleet_signin"
    assert result["menu_options"] == ["fleet_oauth", "teslemetry"]


# -- options -------------------------------------------------------------------


async def test_options_keep_one_cloud_backup(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    with patch.object(FakePowerwall, "_site_power", _live):
        entry = await _setup(hass, CLOUD)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        # The only backup can't be unlinked; no key or local-only choices.
        assert result["menu_options"] == ["settings", "mqtt", "cloud_backup", "fleet_signin"]
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "cloud_backup"})
        choices = result["data_schema"].schema["cloud_backends"].config["options"]
        assert choices == ["owner_api"]
        await hass.config_entries.async_unload(entry.entry_id)

        both = await _setup_fleet(hass, {**CLOUD, **TESLEMETRY}, "owner_then_fleet")
        result = await hass.config_entries.options.async_init(both.entry_id)
        assert "unlink_account" in result["menu_options"]  # one of two can go
