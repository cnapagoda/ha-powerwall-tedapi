"""2.12.0 (#62): a VPP event can run on a site Tesla lists as not enrolled
in grid services (grid_services_enabled false). Grid services active is
shown whenever Tesla reports grid services at all, and the diagnostics
download carries Tesla's VPP programs answer, to learn its shape."""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.tesla_tedapi.diagnostics import REDACTED, async_get_config_entry_diagnostics

from .conftest import DIN, TESLEMETRY, FakePowerwall
from .test_cloud_only import _live
from .test_fleet import _setup as _setup_fleet
from .test_storm import ACCOUNT, V1R, WIFI, _eid, _refresh, _setup

PROGRAMS = {"programs": [{"id": "prog-1", "name": "Summer VPP", "status": "enrolled",
                          "events": [{"start": "2026-12-14T16:00:00-05:00", "end": "2026-12-14T18:00:00-05:00"}]}],
            "partners": [{"name": "Some Installer Pty Ltd"}]}


async def test_grid_services_shown_on_a_site_not_enrolled(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    fleet.info["components"]["grid_services_enabled"] = False
    fleet.live = {"island_status": "on_grid", "percentage_charged": 30.0, "grid_services_active": True,
                  "grid_services_power": 1280.0, "timestamp": datetime.now(UTC).isoformat()}
    entry = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert hass.states.get(_eid(hass, "binary_sensor", "grid_services_active")).state == "on"
    assert hass.states.get(_eid(hass, "sensor", "grid_services_power")).state == "1280.0"
    assert entry.runtime_data.coordinator.data["cloud_extras"]["grid_services_enabled"] is False


async def test_nothing_reported_no_entities(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    fleet.info["components"].pop("grid_services_enabled", None)
    fleet.live = {"island_status": "on_grid", "percentage_charged": 30.0, "timestamp": datetime.now(UTC).isoformat()}
    await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert _eid(hass, "binary_sensor", "grid_services_active") is None
    assert _eid(hass, "sensor", "grid_services_power") is None


async def test_diagnostics_carry_the_vpp_programs(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.programs = PROGRAMS
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    programs = diagnostics["vpp_programs"]["owner_api"]
    assert programs["programs"] == PROGRAMS["programs"]
    assert programs["partners"] == [{"name": REDACTED}]  # the installer's name
    assert any(request.endswith("/programs") for request in FakePowerwall.cloud_requests)
    assert DIN not in str(diagnostics)


async def test_diagnostics_vpp_programs_refused_and_through_the_fleet_api(hass: HomeAssistant, fake_powerwall,
                                                                         fleet) -> None:
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert "404" in diagnostics["vpp_programs"]["owner_api"]["error"]
    await hass.config_entries.async_unload(entry.entry_id)

    fleet.programs = {"programs": [], "partners": []}
    with patch.object(FakePowerwall, "_site_power", _live):
        cloud_only = await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    diagnostics = await async_get_config_entry_diagnostics(hass, cloud_only)
    assert diagnostics["vpp_programs"] == {"tesla_fleet": {"programs": [], "partners": []}}
    assert any(path.endswith("/programs") for _method, path, _body in fleet.calls)


async def test_no_cloud_backup_no_vpp_programs(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, WIFI)
    await _refresh(hass, entry)
    assert "vpp_programs" not in await async_get_config_entry_diagnostics(hass, entry)
