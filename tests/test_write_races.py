"""A setting written from Home Assistant while a reading, a write-back of a
dropped setting or a cancelled caller is in the way: the newest write wins,
and what follows a write isn't lost."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

from homeassistant.core import HomeAssistant
import pytest

from .conftest import FakeLibraryPowerwall, local
from .test_features import V1R, _eid, _refresh, _setup


async def _wait(condition) -> None:
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("never happened")


async def test_write_during_a_write_back_wins(hass: HomeAssistant, fake_powerwall) -> None:
    """The gateway dropped the export rule and the old value is on its way
    back when a new value is set: the new one is what the gateway ends with."""
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    fake_powerwall.export_rule = None
    started, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def slow(self, mode):
        calls.append(mode)
        if len(calls) == 1:  # the write-back, held on its way
            started.set()
            await release.wait()
        return self.fake.set_grid_export(mode)

    with patch.object(FakeLibraryPowerwall, "set_grid_export", slow, create=True):
        poll = hass.async_create_task(_refresh(hass, entry))
        await started.wait()
        before = coordinator._write_count["grid_export"]
        write = hass.async_create_task(coordinator.async_set_grid_export("never"))
        await _wait(lambda: coordinator._write_count["grid_export"] != before)
        release.set()
        await asyncio.gather(poll, write)
        await hass.async_block_till_done()
    assert calls == ["pv_only", "never"]
    assert fake_powerwall.export_rule == "never"
    assert coordinator.wanted["grid_export"] == "never"
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "select", "grid_export")).state == "never"
    assert coordinator.wanted["grid_export"] == "never"


async def test_write_back_skipped_after_a_write(hass: HomeAssistant, fake_powerwall) -> None:
    """A reading that began before a write finished doesn't put the earlier
    value back over it."""
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    fake_powerwall.export_rule = None
    started, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def slow(self, mode):
        calls.append(mode)
        started.set()
        await release.wait()
        return self.fake.set_grid_export(mode)

    with patch.object(FakeLibraryPowerwall, "set_grid_export", slow, create=True):
        write = hass.async_create_task(coordinator.async_set_grid_export("never"))
        await started.wait()
        poll = hass.async_create_task(_refresh(hass, entry))
        await asyncio.sleep(0.1)  # the reading finds the rule missing and waits its turn
        release.set()
        await asyncio.gather(poll, write)
        await hass.async_block_till_done()
    assert calls == ["never"]
    assert fake_powerwall.export_rule == "never"
    assert coordinator.wanted["grid_export"] == "never"
    assert coordinator.restores["grid_export"] == 0
    assert hass.states.get(_eid(hass, "select", "grid_export")).state == "never"


async def test_reading_begun_before_a_write_shows_the_write(hass: HomeAssistant, fake_powerwall) -> None:
    """A reading that got the reserve before it was changed shows the new one."""
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    started, release = asyncio.Event(), asyncio.Event()
    real = FakeLibraryPowerwall.get_config

    async def slow(self, force: bool = False):
        started.set()
        await release.wait()
        return await real(self, force)

    with patch.object(FakeLibraryPowerwall, "get_config", slow):
        poll = hass.async_create_task(_refresh(hass, entry))   # has read the reserve, now the config
        await started.wait()
        await hass.async_add_executor_job(coordinator._set_reserve, 35)
        assert coordinator._written_since_read("reserve")
        release.set()
        await poll
        await hass.async_block_till_done()
    assert float(hass.states.get(_eid(hass, "number", "backup_reserve")).state) == 35


async def test_cancelled_grid_charging_by_dispatch_is_remembered(hass: HomeAssistant, fake_powerwall) -> None:
    """A dispatch turns Grid charging on and its caller is cancelled during
    the write: the write completes, and it still counts as the dispatch's."""
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(self, mode):
        started.set()
        await release.wait()
        return self.fake.set_grid_charging(mode)

    with patch.object(FakeLibraryPowerwall, "set_grid_charging", slow, create=True):
        caller = hass.async_create_task(coordinator.async_set_grid_charging(True, by_dispatch=True))
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        release.set()
        await hass.async_block_till_done()
    assert ("grid_charging", True) in local(fake_powerwall).writes
    assert coordinator.grid_charging_by_dispatch is True
    assert coordinator.grid_charging_now() is True


async def test_cloud_read_during_a_write_is_not_kept(hass: HomeAssistant, fake_powerwall) -> None:
    """A cloud read that began before a write may hold the values from before
    it: its answer is used once, not kept for the next readings."""
    from .test_features import ACCOUNT

    entry = await _setup(hass, {**V1R, **ACCOUNT})
    coordinator = entry.runtime_data.coordinator
    backend = coordinator.backends[0]
    real = coordinator._read_control_from

    def read_with_a_write(client):
        values = real(client)
        coordinator._forget_cloud_values()   # a write starts (or ends) meanwhile
        return values

    def read() -> dict:
        backend.cache = backend.extras = None
        return coordinator._backend_settings(backend, check=True)

    with patch.object(coordinator, "_read_control_from", read_with_a_write):
        values = await hass.async_add_executor_job(read)
    assert any(value is not None for value in values.values()) and backend.cache is None
    values = await hass.async_add_executor_job(read)
    assert backend.cache is not None and backend.cache[1] == values
    seen = coordinator._cloud_writes_seen
    await hass.async_add_executor_job(coordinator._set_reserve, 30)
    assert coordinator._cloud_writes_seen == seen + 2 and backend.cache is None


async def test_cancelled_grid_charging_write_that_fails_is_logged(hass: HomeAssistant, fake_powerwall,
                                                                  caplog) -> None:
    """The caller is gone when the write fails: the error is logged, and the
    setting doesn't count as turned on by the dispatch."""
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    started, release = asyncio.Event(), asyncio.Event()

    async def failing(self, mode):
        started.set()
        await release.wait()
        raise RuntimeError("gateway gone")

    with patch.object(FakeLibraryPowerwall, "set_grid_charging", failing, create=True):
        caller = hass.async_create_task(coordinator.async_set_grid_charging(True, by_dispatch=True))
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        release.set()
        await hass.async_block_till_done()
    assert coordinator.grid_charging_by_dispatch is False
    assert "Grid charging write failed after its caller was stopped" in caplog.text
