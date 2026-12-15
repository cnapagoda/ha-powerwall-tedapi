"""#58: Grid connected and Grid status say where the status came from
(`source`: local or cloud) and when the gateway last gave one (`read_at`):
kept while the cloud's status is shown, not across a restart, and not moved
by a reading the gateway didn't give."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import TESLEMETRY, local
from .test_fleet import _setup as _setup_fleet
from .test_polling_and_cloud import _poll
from .test_storm import V1R, _eid, _refresh, _setup


def _attrs(hass: HomeAssistant) -> list[dict]:
    return [dict(hass.states.get(_eid(hass, platform, key)).attributes)
            for platform, key in (("binary_sensor", "grid_connected"), ("sensor", "grid_status"))]


def _down(*_args, **_kwargs):
    raise ConnectionError("gateway down")


async def test_read_at_follows_the_gateway_reads(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    entry = await _setup(hass, V1R)
    first = dt_util.utcnow().isoformat()
    for attrs in _attrs(hass):
        assert attrs["source"] == "local" and attrs["read_at"] == first
    freezer.tick(timedelta(seconds=30))
    await _refresh(hass, entry)
    later = dt_util.utcnow().isoformat()
    assert later != first
    assert all(attrs["read_at"] == later for attrs in _attrs(hass))

    # A reading without a grid status the gateway gave doesn't move it.
    fake_powerwall.grid = None
    freezer.tick(timedelta(seconds=30))
    await _refresh(hass, entry)
    assert entry.runtime_data.coordinator.grid_status_at.isoformat() == later


async def test_a_held_reading_does_not_move_it(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """Fast polling: a fast poll the gateway doesn't answer shows the last
    readings for one poll ("held"); that isn't a new grid status."""
    from aiopytedapi import GatewayConnectionError  # noqa: PLC0415

    entry = await _setup(hass, V1R, {"power_interval": 5})
    coordinator = entry.runtime_data.coordinator
    freezer.tick(timedelta(seconds=5))
    await _poll(hass, entry)
    assert coordinator.data["held"] is False and coordinator.data["full_read"] is False
    fresh = dt_util.utcnow().isoformat()
    assert all(attrs["read_at"] == fresh for attrs in _attrs(hass))

    def no_answer():
        raise GatewayConnectionError("no answer from the gateway within 10 s")

    local(fake_powerwall).level = no_answer
    freezer.tick(timedelta(seconds=5))
    await _poll(hass, entry)
    assert coordinator.data["held"] is True
    assert all(attrs["read_at"] == fresh and attrs["source"] == "local" for attrs in _attrs(hass))


async def test_kept_while_the_cloud_status_shows(hass: HomeAssistant, fake_powerwall, fleet, freezer) -> None:
    stamp = datetime.now(UTC).isoformat()
    fleet.live = {"grid_status": "Active", "island_status": "on_grid", "timestamp": stamp}
    entry = await _setup_fleet(hass, {**V1R, **TESLEMETRY}, options={"cloud_readings": True})
    read_at = _attrs(hass)[0]["read_at"]
    assert read_at is not None

    freezer.tick(timedelta(seconds=30))
    fake_powerwall.fail_local = True
    local(fake_powerwall).power = _down
    fleet.live = {**fleet.live, "timestamp": datetime.now(UTC).isoformat()}
    entry.runtime_data.coordinator.backends[0].live = None
    await _refresh(hass, entry)
    for attrs in _attrs(hass):
        assert attrs["source"] == "cloud" and attrs["read_at"] == read_at


async def test_none_until_the_gateway_gives_one(hass: HomeAssistant, fake_powerwall, fleet) -> None:
    """Started while the gateway can't be reached: the cloud's status, with
    no gateway read time (it isn't kept across restarts)."""
    fleet.live = {"grid_status": "Active", "island_status": "on_grid", "timestamp": datetime.now(UTC).isoformat()}
    fake_powerwall.fail_local = True
    await _setup_fleet(hass, {**V1R, **TESLEMETRY}, options={"cloud_readings": True})
    for attrs in _attrs(hass):
        assert attrs["source"] == "cloud" and attrs["read_at"] is None
