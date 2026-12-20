"""2.4.0: grid outage tracking from the gateway's grid status."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.tesla_tedapi.const import DOMAIN, EVENT_GRID_OUTAGE
from custom_components.tesla_tedapi.outages import OutageTracker, month_start

from .conftest import local
from .test_storm import ACCOUNT, V1R, _eid, _refresh, _setup

T0 = datetime(2026, 10, 31, 3, 0, tzinfo=dt_util.UTC)


def _state(hass: HomeAssistant, key: str):
    return hass.states.get(_eid(hass, "sensor", key))


# ---- the tracker itself ----

def test_outage_counted_once_with_duration() -> None:
    t = OutageTracker()
    assert t.update("UP", T0) is None
    started = t.update("DOWN", T0 + timedelta(minutes=1))
    assert started.phase == "started"
    assert t.update("DOWN", T0 + timedelta(minutes=2)) is None  # still the same outage
    assert t.update("SYNCING", T0 + timedelta(minutes=10)) is None  # not back until UP
    ended = t.update("UP", T0 + timedelta(minutes=11))
    assert ended.phase == "ended" and ended.duration_seconds == 600
    s = t.summary(T0 + timedelta(minutes=12))
    assert s["month_count"] == 1 and s["month_seconds"] == 600 and s["total_count"] == 1
    assert s["last_start"] == T0 + timedelta(minutes=1) and s["last_duration"] == 600
    assert s["ongoing"] is False


def test_unknown_status_changes_nothing() -> None:
    t = OutageTracker()
    t.update("UP", T0)
    assert t.update(None, T0 + timedelta(minutes=1)) is None
    assert t.summary(T0)["month_count"] == 0


def test_intentional_run_is_not_an_outage() -> None:
    t = OutageTracker()
    assert t.update("DOWN", T0, intentional=True) is None
    # The run ended (no longer intentional) before the grid synced back.
    assert t.update("SYNCING", T0 + timedelta(minutes=5)) is None
    assert t.update("UP", T0 + timedelta(minutes=6)) is None
    assert t.summary(T0)["month_count"] == 0
    assert t.ongoing_seconds(T0) is None


def test_ongoing_outage_counts_as_last() -> None:
    t = OutageTracker()
    t.update("UP", T0)
    t.update("DOWN", T0)
    s = t.summary(T0 + timedelta(minutes=3))
    assert s["ongoing"] is True and s["last_start"] == T0 and s["last_end"] is None
    assert s["month_seconds"] == 180


def test_new_month_resets_the_month_counts() -> None:
    t = OutageTracker()
    t.update("DOWN", T0)
    t.update("UP", T0 + timedelta(minutes=5))
    november = datetime(2026, 11, 2, 3, 0, tzinfo=dt_util.UTC)
    s = t.summary(november)
    assert s["month_count"] == 0 and s["month_seconds"] == 0 and s["total_count"] == 1
    assert s["month"] == dt_util.as_local(november).strftime("%Y-%m")
    assert s["last_duration"] == 300  # the last outage is still the last one


@pytest.fixture
def adelaide():
    """The HA time zone for the month boundary tests."""
    previous = dt_util.get_default_time_zone()
    zone = dt_util.get_time_zone("Australia/Adelaide")
    dt_util.set_default_time_zone(zone)
    yield zone
    dt_util.set_default_time_zone(previous)


def test_outage_across_month_end_is_split_at_midnight(adelaide) -> None:
    """23:00 on 31 Oct to 01:00 on 1 Nov (local): October keeps the outage and
    its hour up to midnight; November counts it too, with the hour after."""
    t = OutageTracker()
    t.update("UP", datetime(2026, 10, 31, 22, 0, tzinfo=adelaide))
    t.update("DOWN", datetime(2026, 10, 31, 23, 0, tzinfo=adelaide))
    october = t.summary(datetime(2026, 10, 31, 23, 59, 59, tzinfo=adelaide))
    assert october["month"] == "2026-10" and october["month_count"] == 1
    assert october["month_seconds"] == pytest.approx(3599)
    # Still out at the rollover: November counts it from midnight.
    november = t.summary(datetime(2026, 11, 1, 0, 30, tzinfo=adelaide))
    assert november["month"] == "2026-11" and november["month_count"] == 1
    assert november["month_seconds"] == pytest.approx(1800)
    ended = t.update("UP", datetime(2026, 11, 1, 1, 0, tzinfo=adelaide))
    assert ended.duration_seconds == 7200  # the outage itself is still 2 hours
    s = t.summary(datetime(2026, 11, 1, 2, 0, tzinfo=adelaide))
    assert s["month_count"] == 1 and s["month_seconds"] == pytest.approx(3600)
    assert s["total_count"] == 1 and s["last_duration"] == 7200


def test_outage_spanning_months_and_a_restart(adelaide) -> None:
    """Out from 30 Sep to 2 Nov, with a restart in October: each month counts
    the outage once, with only its own time."""
    t = OutageTracker()
    t.update("DOWN", datetime(2026, 9, 30, 12, 0, tzinfo=adelaide))
    t.update("DOWN", datetime(2026, 10, 15, 0, 0, tzinfo=adelaide))
    restarted = OutageTracker()
    restarted.restore(t.as_dict())
    s = restarted.summary(datetime(2026, 10, 31, 23, 0, tzinfo=adelaide))
    # From local midnight on 1 Oct (daylight saving starts on 4 Oct, so not 30 d 23 h).
    october = (dt_util.as_utc(datetime(2026, 10, 31, 23, 0, tzinfo=adelaide))
               - dt_util.as_utc(datetime(2026, 10, 1, tzinfo=adelaide)))
    assert s["month_count"] == 1 and s["month_seconds"] == pytest.approx(october.total_seconds())
    restarted.update("UP", datetime(2026, 11, 2, 0, 0, tzinfo=adelaide))
    s = restarted.summary(datetime(2026, 11, 2, 1, 0, tzinfo=adelaide))
    assert s["month_count"] == 1 and s["month_seconds"] == pytest.approx(86400)
    assert s["total_count"] == 1


def test_round_trip_through_storage() -> None:
    t = OutageTracker()
    t.update("DOWN", T0)
    t.update("UP", T0 + timedelta(minutes=5))
    t.update("DOWN", T0 + timedelta(minutes=30), intentional=True)
    copy = OutageTracker()
    copy.restore(t.as_dict())
    assert copy.as_dict() == t.as_dict()
    copy.restore({})
    assert copy.current is None and copy.month_count == 0


def test_month_start_is_local_midnight() -> None:
    start = month_start("2026-11")
    assert dt_util.as_local(start).day == 1 and dt_util.as_local(start).hour == 0


# ---- in Home Assistant ----

async def test_outage_sensors_and_events(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_GRID_OUTAGE)
    assert _state(hass, "grid_outages_month").state == "0"
    assert _state(hass, "last_grid_outage").state == "unknown"

    fake_powerwall.grid = "DOWN"
    await _refresh(hass, entry)
    assert [e.data["phase"] for e in events] == ["started"]
    assert _state(hass, "grid_outages_month").state == "1"
    assert _state(hass, "last_grid_outage").attributes["ongoing"] is True

    with patch("custom_components.tesla_tedapi.coordinator.dt_util.utcnow",
               return_value=dt_util.utcnow() + timedelta(minutes=12)):
        fake_powerwall.grid = "UP"
        await _refresh(hass, entry)
    assert [e.data["phase"] for e in events] == ["started", "ended"]
    assert 11 <= events[-1].data["duration_seconds"] / 60 <= 13
    assert 11 <= float(_state(hass, "last_grid_outage_duration").state) <= 13
    state = _state(hass, "grid_outage_time_month")
    assert 11 <= float(state.state) <= 13
    assert state.attributes["state_class"] == "total"
    assert _state(hass, "last_grid_outage").attributes["ongoing"] is False


async def test_unreachable_gateway_is_not_an_outage(hass: HomeAssistant, fake_powerwall) -> None:
    """With a cloud backup the coordinator keeps going while the gateway is
    unreachable: no outage, and the history stays available."""
    entry = await _setup(hass, {**V1R, **ACCOUNT})
    events = async_capture_events(hass, EVENT_GRID_OUTAGE)
    fake_powerwall.fail_local = True
    local(fake_powerwall).power = lambda: (_ for _ in ()).throw(ConnectionError("down"))
    await _refresh(hass, entry)
    assert events == []
    # The history stays visible meanwhile.
    assert _state(hass, "grid_outages_month").state == "0"


async def test_off_grid_run_is_not_an_outage(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_GRID_OUTAGE)
    await hass.services.async_call(DOMAIN, "go_off_grid", {"confirm": True, "duration_minutes": 30},
                                   blocking=True)
    await _refresh(hass, entry)
    await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True)
    fake_powerwall.grid = "UP"
    await _refresh(hass, entry)
    assert events == []
    assert _state(hass, "grid_outages_month").state == "0"


async def test_counts_survive_a_restart(hass: HomeAssistant, fake_powerwall, hass_storage) -> None:
    entry = await _setup(hass, V1R)
    fake_powerwall.grid = "DOWN"
    await _refresh(hass, entry)
    fake_powerwall.grid = "UP"
    await _refresh(hass, entry)
    saved = entry.runtime_data.coordinator.outages.as_dict()
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = {"version": 1, "key": f"{DOMAIN}.{entry.entry_id}",
                                                   "data": {"outages": saved}}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, "grid_outages_month").state == "1"
    assert entry.runtime_data.coordinator._state_to_save()["outages"]["total_count"] == 1


# ---- 2.13.0: an off-grid run asked for elsewhere is not an outage ----

REQUESTED = ["ScheduledIslandContactorOpen", "SystemIslandedActive"]


async def _poll(hass: HomeAssistant, entry) -> None:
    """A scheduled poll (a refresh asked for is always a full read)."""
    await entry.runtime_data.coordinator._async_refresh(log_failures=True, scheduled=True)  # noqa: SLF001
    await hass.async_block_till_done()


def test_off_grid_run_seen_a_reading_late_is_taken_back() -> None:
    """The alert for the off-grid run came a reading after the grid status:
    the outage is taken out of the counts, and since its start was reported
    its end is too."""
    t = OutageTracker()
    t.update("UP", T0)
    assert t.update("DOWN", T0 + timedelta(seconds=20)).phase == "started"
    taken_back = t.update("DOWN", T0 + timedelta(seconds=40), intentional=True)
    assert taken_back.phase == "taken_back" and taken_back.start == T0 + timedelta(seconds=20)
    s = t.summary(T0 + timedelta(minutes=1))
    assert s["month_count"] == 0 and s["total_count"] == 0 and s["month_seconds"] == 0
    assert s["ongoing"] is False and s["last_start"] is None
    assert t.update("DOWN", T0 + timedelta(minutes=1), intentional=True) is None  # once
    copy = OutageTracker()
    copy.restore(t.as_dict())
    assert copy.as_dict() == t.as_dict() and copy.reported is True
    assert copy.update("SYNCING", T0 + timedelta(minutes=2)) is None
    ended = copy.update("UP", T0 + timedelta(seconds=140))
    assert ended.phase == "ended" and ended.duration_seconds == 120
    s = copy.summary(T0 + timedelta(minutes=3))
    assert s["month_count"] == 0 and s["month_seconds"] == 0 and s["last_start"] is None
    # The next outage is one again.
    assert copy.update("DOWN", T0 + timedelta(minutes=4)).phase == "started"
    assert copy.update("UP", T0 + timedelta(minutes=5)).phase == "ended"
    assert copy.summary(T0 + timedelta(minutes=6))["month_count"] == 1


def test_an_outage_of_some_minutes_is_not_taken_back() -> None:
    """Going off-grid on request during a real outage doesn't undo it."""
    t = OutageTracker()
    t.update("DOWN", T0)
    assert t.update("DOWN", T0 + timedelta(minutes=6), intentional=True) is None
    assert t.update("UP", T0 + timedelta(minutes=10)).duration_seconds == 600
    s = t.summary(T0 + timedelta(minutes=11))
    assert s["month_count"] == 1 and s["month_seconds"] == 600


async def test_off_grid_run_started_elsewhere_is_not_an_outage(hass: HomeAssistant, fake_powerwall) -> None:
    """Go off-grid in the Tesla app (or from another integration): the gateway
    lists its alert for it, and nothing is counted or fired."""
    entry = await _setup(hass, V1R)
    events = async_capture_events(hass, EVENT_GRID_OUTAGE)
    fake_powerwall.grid, fake_powerwall.alert_list = "DOWN", list(REQUESTED)
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "binary_sensor", "grid_connected")).state == "off"
    await _refresh(hass, entry)
    fake_powerwall.grid, fake_powerwall.alert_list = "UP", ["SystemConnectedToGrid"]
    await _refresh(hass, entry)
    assert events == []
    assert _state(hass, "grid_outages_month").state == "0"
    assert _state(hass, "last_grid_outage").state == "unknown"
    # A grid outage has no such alert.
    fake_powerwall.grid, fake_powerwall.alert_list = "DOWN", ["SystemIslandedActive"]
    await _refresh(hass, entry)
    assert [e.data["phase"] for e in events] == ["started"]
    assert _state(hass, "grid_outages_month").state == "1"


async def test_fast_poll_reads_in_full_when_the_grid_status_changes(hass: HomeAssistant, fake_powerwall) -> None:
    """A fast poll carries the last full read's alerts. When its grid status
    differs from the last one, the poll becomes a full read, so the alert for
    an off-grid run is there with the status."""
    entry = await _setup(hass, V1R, {"power_interval": 5})
    coordinator = entry.runtime_data.coordinator
    events = async_capture_events(hass, EVENT_GRID_OUTAGE)
    await _poll(hass, entry)
    assert coordinator.data["full_read"] is False

    fake_powerwall.grid, fake_powerwall.alert_list = "DOWN", list(REQUESTED)
    await _poll(hass, entry)
    assert coordinator.data["full_read"] is True and coordinator.data["grid_status"] == "DOWN"
    await _poll(hass, entry)
    assert coordinator.data["full_read"] is False  # only at the change
    fake_powerwall.grid, fake_powerwall.alert_list = "UP", ["SystemConnectedToGrid"]
    await _poll(hass, entry)
    assert coordinator.data["full_read"] is True
    assert events == [] and _state(hass, "grid_outages_month").state == "0"

    # An outage is reported at that same poll.
    fake_powerwall.grid, fake_powerwall.alert_list = "DOWN", ["SystemIslandedActive"]
    await _poll(hass, entry)
    assert [e.data["phase"] for e in events] == ["started"]


async def test_off_grid_run_known_only_at_the_next_full_read(hass: HomeAssistant, fake_powerwall,
                                                             caplog: pytest.LogCaptureFixture) -> None:
    """The full read at the change failed, so the fast read stood and an
    outage was reported. The next full read shows the off-grid run: the
    outage leaves the counts, and its end is still reported."""
    from aiopytedapi import KeyNotAuthorizedError, TedapiError  # noqa: PLC0415

    entry = await _setup(hass, V1R, {"power_interval": 5})
    coordinator = entry.runtime_data.coordinator
    events = async_capture_events(hass, EVENT_GRID_OUTAGE)
    fake_powerwall.grid, fake_powerwall.alert_list = "DOWN", list(REQUESTED)
    with patch.object(coordinator, "_fetch_full", side_effect=TedapiError("no answer")):
        await _poll(hass, entry)
    assert coordinator.last_update_success is True and coordinator.data["full_read"] is False
    assert [e.data["phase"] for e in events] == ["started"]
    assert _state(hass, "grid_outages_month").state == "1"

    await _poll(hass, entry)  # a fast poll: the alerts are still the old ones
    assert _state(hass, "grid_outages_month").state == "1"
    coordinator._full_at -= 60  # noqa: SLF001
    with caplog.at_level("INFO"):
        await _poll(hass, entry)
    assert "not counted as a grid outage" in caplog.text
    assert _state(hass, "grid_outages_month").state == "0"
    assert _state(hass, "last_grid_outage").state == "unknown"

    fake_powerwall.grid, fake_powerwall.alert_list = "UP", ["SystemConnectedToGrid"]
    await _poll(hass, entry)
    assert [e.data["phase"] for e in events] == ["started", "ended"]
    assert _state(hass, "grid_outages_month").state == "0"
    assert _state(hass, "grid_outage_time_month").state == "0.0"

    # A refused key isn't hidden behind the fast read.
    fake_powerwall.grid = "DOWN"
    with patch.object(coordinator, "_fetch_full", side_effect=KeyNotAuthorizedError("refused", "fingerprint")), \
            pytest.raises(KeyNotAuthorizedError):
        await hass.async_add_executor_job(coordinator._fetch_all)  # noqa: SLF001
