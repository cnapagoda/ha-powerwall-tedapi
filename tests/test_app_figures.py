"""2.13.0: the Tesla app's own day figures (Impact) from the cloud backup.
Self-Powered is Tesla's self_consumption history (the shares of the home's
energy from solar and from the battery, whole per cent), Energy Value its
savings history (Tesla's estimate from the rate plan set in the app). Today's
shares are read every 30 minutes; yesterday's shares and value every 2 hours,
as Tesla revises a day's figures after it ends, and Energy Value shows
yesterday's (today's stays low all day). The shapes are the ones a Powerwall 3
site answered in December 2026; the numbers here are made up."""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.tesla_tedapi.cloud import APP_FIGURE_KINDS, energy_value, self_powered
from custom_components.tesla_tedapi.const import APP_FIGURES, CLOUD_APP_FIGURES_SECONDS, CLOUD_APP_YESTERDAY_SECONDS
from custom_components.tesla_tedapi.coordinator import TedapiCoordinator, _with_missing_figures

from .conftest import TESLEMETRY, FakePowerwall
from .test_fleet import _setup as _setup_fleet
from .test_storm import ACCOUNT, V1R, _eid, _refresh, _setup

SENSORS = tuple(APP_FIGURES)


def _figures(today: date) -> dict[str, dict]:
    return {today.isoformat(): {"solar": 42, "battery": 39, "value": 3.2749},
            (today - timedelta(days=1)).isoformat(): {"solar": 35, "battery": 48, "value": 6.1}}


def _due(entry) -> None:
    """Make the next read of every backup due."""
    for backend in entry.runtime_data.coordinator.backends:
        if backend.figures is not None:
            backend.figures = (backend.figures[0] - CLOUD_APP_FIGURES_SECONDS - 1, backend.figures[1])


def _due_yesterday(entry) -> None:
    """Make the next read of yesterday's figures due as well."""
    _due(entry)
    for backend in entry.runtime_data.coordinator.backends:
        if backend.figures_yesterday_at is not None:
            backend.figures_yesterday_at -= CLOUD_APP_YESTERDAY_SECONDS + 1


def _state(hass: HomeAssistant, key: str):
    return hass.states.get(_eid(hass, "sensor", key))


async def test_figures_through_the_owner_api(hass: HomeAssistant, fake_powerwall) -> None:
    today = dt_util.now().date()
    yesterday = today - timedelta(days=1)
    FakePowerwall.app_figures = _figures(today)
    entry = await _setup(hass, {**V1R, **ACCOUNT})

    state = _state(hass, "self_powered")
    assert state.state == "81" and state.attributes["unit_of_measurement"] == "%"
    assert state.attributes["grid"] == 19 and state.attributes["yesterday"] == 83
    assert state.attributes["day"] == today.isoformat() and state.attributes["cloud_backend"] == "owner_api"
    assert state.attributes["last_updated"]
    assert _state(hass, "self_powered_solar").state == "42"
    assert _state(hass, "self_powered_solar").attributes["yesterday"] == 35
    assert "grid" not in _state(hass, "self_powered_solar").attributes
    assert _state(hass, "self_powered_powerwall").state == "39"
    # Energy Value is yesterday's: today's isn't read at all.
    value = _state(hass, "energy_value")
    assert value.state == "6.1" and value.attributes["day"] == yesterday.isoformat()
    assert "yesterday" not in value.attributes and value.attributes["cloud_backend"] == "owner_api"
    assert value.attributes["unit_of_measurement"] == hass.config.currency
    assert value.attributes["device_class"] == "monetary" and "state_class" not in value.attributes
    assert FakePowerwall.app_figure_reads == [f"self_consumption {today}",
                                              f"self_consumption {yesterday}", f"savings {yesterday}"]

    # Not read again on the next poll, and after 30 minutes today's shares only.
    FakePowerwall.app_figures[today.isoformat()] = {"solar": 44, "battery": 40, "value": 3.9}
    await _refresh(hass, entry)
    assert len(FakePowerwall.app_figure_reads) == 3 and _state(hass, "self_powered").state == "81"
    _due(entry)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads[3:] == [f"self_consumption {today}"]
    assert _state(hass, "self_powered").state == "84" and _state(hass, "self_powered").attributes["grid"] == 16
    assert _state(hass, "energy_value").state == "6.1"

    # Tesla revises a day's figures after it ends: yesterday's are read again
    # every 2 hours.
    FakePowerwall.app_figures[yesterday.isoformat()] = {"solar": 36, "battery": 49, "value": 7.45}
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads[4:] == [f"self_consumption {today}",
                                                  f"self_consumption {yesterday}", f"savings {yesterday}"]
    assert _state(hass, "energy_value").state == "7.45"
    assert _state(hass, "self_powered").attributes["yesterday"] == 85


async def test_a_failed_read_of_yesterday_keeps_its_figures(hass: HomeAssistant, fake_powerwall) -> None:
    today = dt_util.now().date()
    FakePowerwall.app_figures = _figures(today)
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    del FakePowerwall.app_figures[(today - timedelta(days=1)).isoformat()]
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert _state(hass, "energy_value").state == "6.1"
    assert _state(hass, "self_powered").attributes["yesterday"] == 83


async def test_a_missing_value_of_yesterday_is_asked_for_at_every_read(hass: HomeAssistant, fake_powerwall) -> None:
    """Just after midnight Tesla has no Energy Value for the day that ended:
    it's asked for every 30 minutes until it's there, not every 2 hours."""
    today = dt_util.now().date()
    tomorrow = today + timedelta(days=1)
    FakePowerwall.app_figures = _figures(today)
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    FakePowerwall.app_figures = {today.isoformat(): {"solar": 50, "battery": 45},
                                 tomorrow.isoformat(): {"solar": 0, "battery": 100}}
    with patch("custom_components.tesla_tedapi.cloud.site_today", return_value=tomorrow):
        _due(entry)
        await _refresh(hass, entry)
        assert _state(hass, "energy_value").state == "unavailable"
        assert _state(hass, "self_powered").attributes["yesterday"] == 95
        FakePowerwall.app_figure_reads.clear()
        _due(entry)
        await _refresh(hass, entry)
        assert FakePowerwall.app_figure_reads == [f"self_consumption {tomorrow}", f"savings {today}"]
        assert _state(hass, "energy_value").state == "unavailable"

        FakePowerwall.app_figures[today.isoformat()]["value"] = 5.07
        _due(entry)
        await _refresh(hass, entry)
        value = _state(hass, "energy_value")
        assert value.state == "5.07" and value.attributes["day"] == today.isoformat()
        assert _state(hass, "self_powered").attributes["yesterday"] == 95

        # It's there: yesterday's are read every 2 hours again.
        FakePowerwall.app_figure_reads.clear()
        _due(entry)
        await _refresh(hass, entry)
        assert FakePowerwall.app_figure_reads == [f"self_consumption {tomorrow}"]


async def test_a_missing_value_is_not_asked_for_without_its_sensor(hass: HomeAssistant, fake_powerwall) -> None:
    """A site Tesla gives no Energy Value for has no sensor for it, and one
    that is disabled isn't shown: both keep the 2-hourly read."""
    today = dt_util.now().date()
    yesterday = today - timedelta(days=1)
    FakePowerwall.app_figures = {today.isoformat(): {"solar": 42, "battery": 39},
                                 yesterday.isoformat(): {"solar": 35, "battery": 48}}
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    assert _eid(hass, "sensor", "energy_value") is None
    FakePowerwall.app_figure_reads.clear()
    _due(entry)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads == [f"self_consumption {today}"]

    FakePowerwall.app_figures[yesterday.isoformat()]["value"] = 6.1
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert _state(hass, "energy_value").state == "6.1"
    er.async_get(hass).async_update_entity(_eid(hass, "sensor", "energy_value"),
                                           disabled_by=er.RegistryEntryDisabler.USER)
    del FakePowerwall.app_figures[yesterday.isoformat()]["value"]
    _due_yesterday(entry)
    await _refresh(hass, entry)
    FakePowerwall.app_figure_reads.clear()
    _due(entry)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads == [f"self_consumption {today}"]


async def test_yesterday_is_read_again_after_midnight(hass: HomeAssistant, fake_powerwall) -> None:
    today = dt_util.now().date()
    tomorrow = today + timedelta(days=1)
    FakePowerwall.app_figures = _figures(today)
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    FakePowerwall.app_figures = {today.isoformat(): {"solar": 50, "battery": 45, "value": 7.5},
                                 tomorrow.isoformat(): {"solar": 0, "battery": 100, "value": 0.4}}
    FakePowerwall.app_figure_reads.clear()
    _due(entry)
    with patch("custom_components.tesla_tedapi.cloud.site_today", return_value=tomorrow):
        await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads == [f"self_consumption {tomorrow}",
                                              f"self_consumption {today}", f"savings {today}"]
    state = _state(hass, "self_powered")
    assert state.state == "100" and state.attributes["grid"] == 0 and state.attributes["yesterday"] == 95
    assert state.attributes["day"] == tomorrow.isoformat()
    value = _state(hass, "energy_value")
    assert value.state == "7.5" and value.attributes["day"] == today.isoformat()


async def test_figures_through_a_fleet_api_sign_in(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    fleet.info["installation_time_zone"] = "Australia/Adelaide"
    today = dt_util.now(ZoneInfo("Australia/Adelaide")).date()
    fleet.app_figures = _figures(today)
    await _setup_fleet(hass, {"connection_mode": "cloud", "scan_interval": 30, **TESLEMETRY})
    assert _state(hass, "self_powered").state == "81"
    assert _state(hass, "self_powered").attributes["cloud_backend"] == "tesla_fleet"
    assert _state(hass, "energy_value").state == "6.1"
    asked = [path.split("?")[1] for _, path, _ in fleet.calls if "kind=s" in path]
    assert len(asked) == 3 and all("period=day" in q and "time_zone=Australia%2FAdelaide" in q for q in asked)
    assert [q.split("&")[0] for q in asked] == ["kind=self_consumption"] * 2 + ["kind=savings"]
    assert f"start_date={today}T00%3A00%3A00%2B" in asked[0] and f"end_date={today}T23%3A59%3A59%2B" in asked[0]
    assert all(f"start_date={today - timedelta(days=1)}T00" in q for q in asked[1:])


async def test_the_owner_api_first_with_both_backups(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    """Tesla Fleet's Energy Value lagged behind the app's, and had none for
    the day yet, while the Owner API gave the app's own (December 2026): the
    Owner API is asked first even when Tesla Fleet comes first, and Tesla
    Fleet isn't asked while it gives every figure."""
    today = dt_util.now().date()
    FakePowerwall.app_figures = _figures(today)
    fleet.app_figures = {today.isoformat(): {"solar": 40, "battery": 41},
                         (today - timedelta(days=1)).isoformat(): {"solar": 35, "battery": 48, "value": 5.5}}
    await _setup_fleet(hass, {**V1R, **ACCOUNT, **TESLEMETRY}, "fleet_then_owner")
    assert _state(hass, "self_powered").state == "81" and _state(hass, "energy_value").state == "6.1"
    assert _state(hass, "self_powered").attributes["cloud_backend"] == "owner_api"
    assert not [path for _, path, _ in fleet.calls if "kind=s" in path]


async def test_a_figure_from_the_next_backup(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    """A figure the first backup doesn't give comes from the next one; the
    first one's figures stay."""
    today = dt_util.now().date()
    FakePowerwall.app_figures, FakePowerwall.app_value_missing = _figures(today), True
    fleet.app_figures = {today.isoformat(): {"solar": 40, "battery": 41, "value": 2.5},
                         (today - timedelta(days=1)).isoformat(): {"solar": 1, "battery": 2, "value": 5.5}}
    await _setup_fleet(hass, {**V1R, **ACCOUNT, **TESLEMETRY}, "fleet_then_owner")
    state = _state(hass, "self_powered")
    assert state.state == "81" and state.attributes["yesterday"] == 83
    assert state.attributes["cloud_backend"] == "owner_api, tesla_fleet"
    assert _state(hass, "energy_value").state == "5.5"


def test_missing_figures_of_the_same_days_only() -> None:
    day = date(2026, 12, 22)
    found = {"today": {"day": day, "solar": 41, "battery": 58}, "yesterday": None, "backend": "owner_api"}
    other = {"today": {"day": day, "solar": 36, "value": 0.33},
             "yesterday": {"day": day - timedelta(days=1), "value": 5.28}, "backend": "tesla_fleet"}
    assert _with_missing_figures(found, other) == {
        "today": {"day": day, "solar": 41, "battery": 58, "value": 0.33},
        "yesterday": {"day": day - timedelta(days=1), "value": 5.28}, "backend": "owner_api, tesla_fleet"}
    # Read on the other side of midnight, or nothing to add: as it was.
    assert _with_missing_figures(found, {**other, "today": {"day": day - timedelta(days=1), "value": 1.0}}) is found
    assert _with_missing_figures(found, {"today": {"day": day, "solar": 1}, "yesterday": None,
                                         "backend": "tesla_fleet"}) == found


async def test_a_backup_without_the_value(hass: HomeAssistant, fake_powerwall) -> None:
    """Tesla answers HTTP 404 for a history kind it doesn't have: that kind
    isn't asked for again, and its sensor isn't made."""
    today = dt_util.now().date()
    FakePowerwall.app_figures, FakePowerwall.app_value_missing = _figures(today), True
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    assert _state(hass, "self_powered").state == "81" and _eid(hass, "sensor", "energy_value") is None
    yesterday = today - timedelta(days=1)
    assert FakePowerwall.app_figure_reads.count(f"savings {yesterday}") == 1
    FakePowerwall.app_figure_reads.clear()
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads == [f"self_consumption {today}", f"self_consumption {yesterday}"]


async def test_a_backup_without_the_figures(hass: HomeAssistant, fake_powerwall) -> None:
    today = dt_util.now().date()
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    assert FakePowerwall.app_figure_reads == [f"self_consumption {today}"]
    assert not any(_eid(hass, "sensor", key) for key in SENSORS)
    assert entry.runtime_data.coordinator.data["app_figures"] is None
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert len(FakePowerwall.app_figure_reads) == 1  # no shares: not asked again


async def test_no_figures_yet_then_reported(hass: HomeAssistant, fake_powerwall) -> None:
    """Tesla has no entry for the day yet: the sensors are made once it has."""
    today = dt_util.now().date()
    FakePowerwall.app_figures = {}
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    assert not any(_eid(hass, "sensor", key) for key in SENSORS)
    FakePowerwall.app_figures = {today.isoformat(): {"solar": 10, "battery": 0}}
    _due(entry)
    await _refresh(hass, entry)
    state = _state(hass, "self_powered")
    assert state.state == "10" and state.attributes["yesterday"] is None
    assert _eid(hass, "sensor", "energy_value") is None
    FakePowerwall.app_figures[(today - timedelta(days=1)).isoformat()] = {"value": 0.0}
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert _state(hass, "energy_value").state == "0.0"


async def test_the_last_figures_stay_while_tesla_does_not_answer(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.app_figures = _figures(dt_util.now().date())
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    FakePowerwall.cloud_reads_fail = True
    _due_yesterday(entry)
    await _refresh(hass, entry)
    assert _state(hass, "self_powered").state == "81" and _state(hass, "energy_value").state == "6.1"
    assert _state(hass, "self_powered").attributes["yesterday"] == 83
    assert not entry.runtime_data.coordinator.backends[0].figures_unsupported


async def test_not_read_while_every_sensor_is_disabled(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.app_figures = _figures(dt_util.now().date())
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    registry = er.async_get(hass)
    for key in SENSORS:
        registry.async_update_entity(_eid(hass, "sensor", key), disabled_by=er.RegistryEntryDisabler.USER)
    FakePowerwall.app_figure_reads.clear()
    _due(entry)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads == []
    registry.async_update_entity(_eid(hass, "sensor", "energy_value"), disabled_by=None)
    await _refresh(hass, entry)
    assert FakePowerwall.app_figure_reads == [f"self_consumption {dt_util.now().date()}"]


async def test_the_sensors_go_with_the_cloud_backup(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.app_figures = _figures(dt_util.now().date())
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    assert all(_eid(hass, "sensor", key) for key in SENSORS)
    hass.config_entries.async_update_entry(entry, options={"cloud_backends": "none"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not any(_eid(hass, "sensor", key) for key in SENSORS)
    assert "app_figures" not in entry.runtime_data.coordinator.data


async def test_no_cloud_backup_no_figures(hass: HomeAssistant, fake_powerwall) -> None:
    FakePowerwall.app_figures = _figures(dt_util.now().date())
    entry = await _setup(hass, V1R)
    assert FakePowerwall.app_figure_reads == []
    assert not any(_eid(hass, "sensor", key) for key in SENSORS)
    assert "app_figures" not in entry.runtime_data.coordinator.data


async def test_an_answer_for_another_day_is_not_yesterday(hass: HomeAssistant, fake_powerwall) -> None:
    today = dt_util.now().date()
    FakePowerwall.app_figures = _figures(today)
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    backend = entry.runtime_data.coordinator.backends[0]
    client = backend.get_client()
    old = {"day": today - timedelta(days=3), "solar": 1, "battery": 2, "self_powered": 3, "grid": 97}
    client.get_self_powered = lambda day=None: old if day else {**old, "day": today}
    client.get_energy_value = lambda day=None: None
    backend.figures = None
    await _refresh(hass, entry)
    state = _state(hass, "self_powered")
    assert state.state == "3" and state.attributes["yesterday"] is None
    assert _state(hass, "energy_value").state == "unavailable"


def test_figures_of_one_day_only() -> None:
    """A value for another day than the shares (read around midnight) isn't
    shown beside them."""
    day = date(2026, 12, 18)
    client = SimpleNamespace(get_self_powered=lambda _: {"day": day, "solar": 20, "battery": 30},
                             get_energy_value=lambda _: {"day": day + timedelta(days=1), "value": 0.0})
    backend = SimpleNamespace(figures_unsupported=set(), label="Owner API", get_client=lambda: client)
    figures_of = TedapiCoordinator._app_figures_of
    assert figures_of(backend, None, APP_FIGURE_KINDS) == {"day": day, "solar": 20, "battery": 30}
    client.get_self_powered = lambda _: None
    assert figures_of(backend, None, APP_FIGURE_KINDS) == {"day": day + timedelta(days=1), "value": 0.0}
    client.get_energy_value = lambda _: None
    assert figures_of(backend, None, APP_FIGURE_KINDS) is None


def test_self_powered_answers() -> None:
    entry = {"timestamp": "2026-12-18T00:00:00+10:30", "solar": 28, "battery": 57}
    assert self_powered({"period": "day", "time_series": [entry]}) == {
        "day": date(2026, 12, 18), "solar": 28, "battery": 57, "self_powered": 85, "grid": 15}
    # The last usable entry counts.
    later = {"timestamp": "2026-12-19T00:00:00+10:30", "solar": 70, "battery": 31}
    assert self_powered({"time_series": [entry, later, {"timestamp": "2026-12-20T00:00:00+10:30"}]}) == {
        "day": date(2026, 12, 19), "solar": 70, "battery": 31, "self_powered": 101, "grid": 0}
    for answer in (None, {}, {"time_series": None}, {"time_series": ["x", {"solar": 1, "battery": 2}]},
                   {"time_series": [{**entry, "timestamp": "soon"}]}, {"time_series": [{**entry, "solar": True}]},
                   {"time_series": [{**entry, "battery": None}]}):
        assert self_powered(answer) is None


def test_energy_value_answers() -> None:
    entry = {"timestamp": "2026-12-18T00:00:00+10:30", "value": 5.239999999999998, "cost": 0}
    found = {"day": date(2026, 12, 18), "value": 5.24}
    assert energy_value({"response": [entry], "count": 1}) == found
    assert energy_value({"response": {"time_series": [entry]}}) == found
    assert energy_value({"response": [{**entry, "value": -1}]}) == {"day": date(2026, 12, 18), "value": -1.0}
    for answer in (None, [], {}, {"response": []}, {"response": {}}, {"response": [{"value": 1.0}]},
                   {"response": [{**entry, "value": "5"}]}, {"response": [{**entry, "value": False}]}):
        assert energy_value(answer) is None
