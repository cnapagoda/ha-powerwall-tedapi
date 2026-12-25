"""Sudden battery capacity drop (2.13.0): a pack whose full capacity falls
by a quarter from one day to the next gets a repair, until it is back."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.tesla_tedapi import wear
from custom_components.tesla_tedapi.const import DOMAIN

from .conftest import FakePowerwall
from .test_storm import V1R, _refresh, _setup

START = datetime(2026, 12, 1, 8, 0)
POD = "TEPOD--1707000-11-J--TG0123456789AB"
SERIAL = "TG0123456789AB"


def _read(drops: wear.CapacityDrops, minutes: float, **packs: object) -> dict:
    drops.update(START + timedelta(minutes=minutes), packs)
    return drops.dropped()


def test_drop_and_recovery() -> None:
    drops = wear.CapacityDrops()
    assert _read(drops, 0, a=12.3, b=12.4, c=12.2) == {}
    assert _read(drops, 60, a=12.3, b=12.4, c=12.2) == {}
    # Two of three packs at half overnight: not on the first reading, and not
    # before a quarter of an hour.
    assert _read(drops, 600, a=6.3, b=6.2, c=12.2) == {}
    assert _read(drops, 605, a=6.3, b=6.2, c=12.2) == {}
    dropped = _read(drops, 615, a=6.3, b=6.2, c=12.2)
    assert dropped == {"a": {"from": 12.3, "to": 6.3, "since": (START + timedelta(minutes=615)).timestamp()},
                       "b": {"from": 12.4, "to": 6.2, "since": (START + timedelta(minutes=615)).timestamp()}}
    # It stays, days later and at a little more: the baseline waits.
    assert set(_read(drops, 5 * 1440, a=6.3, b=9.9, c=12.2)) == {"a", "b"}
    assert drops.packs["a"]["baseline"] == 12.3
    # Back within 15 % of the baseline for two readings in a row.
    assert set(_read(drops, 5 * 1440 + 5, a=12.0, b=10.6, c=12.2)) == {"a", "b"}
    assert set(_read(drops, 5 * 1440 + 10, a=6.3, b=10.6, c=12.2)) == {"a"}
    assert set(_read(drops, 5 * 1440 + 15, a=12.0, b=10.6, c=12.2)) == {"a"}
    assert _read(drops, 5 * 1440 + 20, a=12.0, b=10.6, c=12.2) == {}
    # And it can drop again.
    _read(drops, 5 * 1440 + 30, a=6.0, b=10.6, c=12.2)
    assert set(_read(drops, 5 * 1440 + 50, a=6.0, b=10.6, c=12.2)) == {"a"}


def test_what_is_not_a_drop() -> None:
    drops = wear.CapacityDrops()
    # One low reading between normal ones; readings that aren't.
    _read(drops, 0, a=13.0)
    _read(drops, 5, a=6.0)
    _read(drops, 10, a=13.0)
    assert _read(drops, 30, a=6.0) == {} and drops.packs["a"]["low"] == 1
    for bad in (None, 0, -1, True, "6.0"):
        assert _read(drops, 60, a=bad) == {}
    assert drops.packs["a"]["low"] == 1
    _read(drops, 70, a=13.0)
    # A slow fall, 3 % a day: the baseline follows a day behind.
    kwh = 13.0
    for day in range(1, 40):
        kwh *= 0.97
        for minutes in (0, 30, 60):
            assert _read(drops, day * 1440 + minutes, a=kwh) == {}
    assert drops.packs["a"]["baseline"] < 5
    # Not read for more than two days: whatever happened wasn't seen, so it
    # starts over.
    drops = wear.CapacityDrops()
    _read(drops, 0, a=13.0)
    for minutes in (0, 20, 40):
        assert _read(drops, 3 * 1440 + minutes, a=6.0) == {}
    assert drops.packs["a"]["baseline"] == 6.0
    # A replaced pack has its own baseline; the old one is forgotten in time.
    _read(drops, 4 * 1440, a=6.0, b=3.0)
    assert _read(drops, 4 * 1440 + 30, b=3.0) == {} and set(drops.packs) == {"a", "b"}
    _read(drops, 40 * 1440, b=3.0)
    assert set(drops.packs) == {"b"}


def test_saved_and_restored() -> None:
    drops = wear.CapacityDrops()
    _read(drops, 0, a=13.0, b=13.1, c=13.2)
    _read(drops, 30, a=6.0, b=13.2, c=6.6)
    _read(drops, 60, a=6.0, b=13.2, c=13.2)
    _read(drops, 65, c=6.6)
    restored = wear.CapacityDrops()
    restored.restore(drops.as_dict())
    assert restored.as_dict() == drops.as_dict()
    assert set(restored.dropped()) == {"a"} and restored.packs["b"]["peak"] == 13.2
    assert restored.packs["c"]["low"] == 1
    # The pending low reading counts on after a restart.
    assert set(_read(restored, 90, a=6.0, b=13.2, c=6.6)) == {"a", "c"}
    restored = wear.CapacityDrops()
    restored.restore(None)
    restored.restore({"a": "junk", "b": {"baseline": 13.0}, "c": {"baseline": 0, "day": 1, "peak": 1, "seen": 1},
                      "d": {"baseline": 13.0, "day": 739951, "peak": 13.0, "seen": 739951, "low": "x",
                            "drop": {"from": 13.0}}})
    assert set(restored.packs) == {"d"}
    assert restored.packs["d"]["low"] == 0 and restored.dropped() == {}


def _pack_at(wh: object):
    """The fake gateway's pack reports this full capacity (Wh)."""
    original = FakePowerwall.vitals

    def vitals(self):
        data = original(self)
        data[POD] = {**data[POD], "POD_nom_full_pack_energy": wh}
        return data

    return patch.object(FakePowerwall, "vitals", vitals)


def _issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"battery_capacity_drop_{entry.entry_id}_{SERIAL}")


async def _later(hass: HomeAssistant, entry, freezer, minutes: int = 10) -> None:
    freezer.tick(timedelta(minutes=minutes))
    await _refresh(hass, entry)


async def test_repair_for_a_dropped_pack(hass: HomeAssistant, fake_powerwall, freezer, caplog) -> None:
    freezer.move_to("2026-12-01T02:00:00+00:00")
    entry = await _setup(hass, V1R)  # the pack at 13.9 kWh
    coordinator = entry.runtime_data.coordinator
    await _later(hass, entry, freezer)
    assert _issue(hass, entry) is None
    with _pack_at(7000):
        await _later(hass, entry, freezer)
        assert _issue(hass, entry) is None  # one reading
        await _later(hass, entry, freezer, 20)
        issue = _issue(hass, entry)
        assert issue is not None and issue.translation_key == "battery_capacity_drop"
        assert issue.is_fixable is False and issue.severity is ir.IssueSeverity.WARNING
        assert issue.translation_placeholders == {"name": "Powerwall 3", "before": "13.9", "after": "7.0",
                                                  "percent": "50"}
        assert "the full capacity of Powerwall 3 fell from 13.90 to 7.00 kWh" in caplog.text
        assert SERIAL not in str(issue.translation_placeholders)
        await _later(hass, entry, freezer)
        assert caplog.text.count("fell from") == 1  # raised once

        # A reload keeps it (so Ignore stays), and the baseline with it.
        assert coordinator._state_to_save()["capacity_drops"][SERIAL]["baseline"] == 13.9
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert _issue(hass, entry) is not None
        coordinator = entry.runtime_data.coordinator
        assert coordinator.capacity_drops.packs[SERIAL]["baseline"] == 13.9
        assert caplog.text.count("fell from") == 1
        # A pack without a value in a reading is skipped.
    with _pack_at(None):
        await _later(hass, entry, freezer)
    assert _issue(hass, entry) is not None
    # Back at 13.9 kWh for two readings: cleared.
    await _later(hass, entry, freezer)
    assert _issue(hass, entry) is not None
    await _later(hass, entry, freezer)
    assert _issue(hass, entry) is None
    assert "a battery's full capacity is back" in caplog.text


async def test_repair_is_raised_again_after_a_restart(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """Home Assistant drops the repair when it stops; the saved state brings
    it back at the first reading, also for a pack that isn't read just then."""
    freezer.move_to("2026-12-01T02:00:00+00:00")
    entry = await _setup(hass, V1R)
    with _pack_at(7000):
        await _later(hass, entry, freezer)
        await _later(hass, entry, freezer, 20)
    assert _issue(hass, entry) is not None
    coordinator = entry.runtime_data.coordinator
    ir.async_delete_issue(hass, DOMAIN, _issue(hass, entry).issue_id)
    coordinator._drop_issues = set()
    with patch.object(FakePowerwall, "vitals", side_effect=ConnectionError("gateway hiccup")):
        await _refresh(hass, entry)
    assert _issue(hass, entry).translation_placeholders["name"] == "Powerwall 3"


async def test_no_repair_while_calibrating(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    freezer.move_to("2026-12-01T02:00:00+00:00")
    entry = await _setup(hass, V1R)
    FakePowerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested"]
    with _pack_at(7000):
        for _ in range(4):
            await _later(hass, entry, freezer)
        assert _issue(hass, entry) is None
        assert entry.runtime_data.coordinator.capacity_drops.packs[SERIAL]["low"] == 0


async def test_repair_with_a_request_that_stays_listed(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    """#68: a request there since the setup is no calibration, so the check runs."""
    freezer.move_to("2026-12-01T02:00:00+00:00")
    FakePowerwall.alert_list = ["SystemConnectedToGrid", "CalibrationRequested"]
    entry = await _setup(hass, V1R)
    with _pack_at(7000):
        await _later(hass, entry, freezer)
        await _later(hass, entry, freezer, 20)
    assert _issue(hass, entry) is not None


async def test_repair_goes_with_the_entry(hass: HomeAssistant, fake_powerwall, freezer) -> None:
    freezer.move_to("2026-12-01T02:00:00+00:00")
    entry = await _setup(hass, V1R)
    with _pack_at(7000):
        await _later(hass, entry, freezer)
        await _later(hass, entry, freezer, 20)
    assert _issue(hass, entry) is not None
    other = ir.async_create_issue(hass, DOMAIN, "battery_capacity_drop_another_entry_X", is_fixable=False,
                                  severity=ir.IssueSeverity.WARNING, translation_key="battery_capacity_drop",
                                  translation_placeholders={"name": "x", "before": "1", "after": "1", "percent": "1"})
    assert other is None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is not None  # unload leaves it
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, "battery_capacity_drop_another_entry_X") is not None
