"""2.13.0: Time-Based Control's strategy (the Tesla app's Cost Saving and
Balanced) as a select, read from the gateway's config and written over the
signed connection. Whether the Powerwall acts on it is for the live test."""
from __future__ import annotations

import logging
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from .conftest import FakePowerwall, local
from .test_storm import ACCOUNT, V1R, WIFI, _eid, _refresh, _setup


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call("select", "select_option", {
        "entity_id": _eid(hass, "select", "tou_strategy"), "option": option}, blocking=True)


def _writes(fake_powerwall) -> list[str]:
    return [value for what, value in local(fake_powerwall).writes if what == "tou_strategy"]


async def test_read_and_write(hass: HomeAssistant, fake_powerwall) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, V1R)
    state = hass.states.get(_eid(hass, "select", "tou_strategy"))
    assert state.state == "economic" and state.attributes["options"] == ["economic", "balanced"]
    assert state.attributes["missing_on_powerwall"] is False and state.attributes["restored_count"] == 0

    await _select(hass, "balanced")
    await _refresh(hass, entry)  # the refresh after a change is debounced
    assert _writes(fake_powerwall) == ["balanced"]
    assert hass.states.get(_eid(hass, "select", "tou_strategy")).state == "balanced"
    coordinator = entry.runtime_data.coordinator
    assert coordinator.command_results["tou_strategy"]["accepted"] == 1
    # Kept for a restart: the strategy to write back if the Powerwall drops it.
    assert coordinator._state_to_save()["tou_strategy_wanted"] == "balanced"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.wanted["tou_strategy"] == "balanced"


async def test_made_once_the_powerwall_reports_a_strategy(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    assert _eid(hass, "select", "tou_strategy") is None
    fake_powerwall.tou_strategy = "economic"
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "select", "tou_strategy")).state == "economic"
    # A value that isn't one of the two the Tesla app had: unknown, not an error.
    fake_powerwall.tou_strategy = "something_new"
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "select", "tou_strategy")).state == "unknown"


@pytest.mark.parametrize("data", [WIFI, {**WIFI, **ACCOUNT}], ids=["wifi", "wifi with a cloud backup"])
async def test_signed_connection_only(hass: HomeAssistant, fake_powerwall, data) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, data)
    assert _eid(hass, "select", "tou_strategy") is None
    assert entry.runtime_data.coordinator.data["tou_strategy"] is None


async def test_write_the_powerwall_does_not_keep(hass: HomeAssistant, fake_powerwall, caplog) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, V1R)
    coordinator = entry.runtime_data.coordinator
    FakePowerwall.config_writes_ok = False
    with pytest.raises(HomeAssistantError) as err, caplog.at_level(logging.WARNING):
        await _select(hass, "balanced")
    assert err.value.translation_key == "write_failed"
    assert "didn't keep balanced" in caplog.text
    assert coordinator.command_results["tou_strategy"]["not_accepted"] == 1

    def lost(self, strategy, verify=True):
        raise ConnectionError("lost")

    with patch.object(FakePowerwall, "set_tou_strategy", lost), pytest.raises(HomeAssistantError) as err:
        await _select(hass, "balanced")
    assert err.value.translation_key == "write_failed"
    assert coordinator.command_results["tou_strategy"]["not_accepted"] == 2
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "select", "tou_strategy")).state == "economic"
    assert coordinator.wanted["tou_strategy"] is None  # nothing to write back


async def test_needs_the_signed_connection_for_a_write(hass: HomeAssistant, fake_powerwall) -> None:
    fake_powerwall.tou_strategy = "economic"
    await _setup(hass, V1R)
    local(fake_powerwall).tedapi_mode = "full"
    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, "balanced")
    assert err.value.translation_key == "command_needs_v1r"
    assert _writes(fake_powerwall) == []


async def test_strategy_chosen_here_is_written_back_when_dropped(hass: HomeAssistant, fake_powerwall, caplog) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, V1R)
    await _select(hass, "balanced")
    fake_powerwall.tou_strategy = None  # the gateway's config loses it
    with caplog.at_level(logging.INFO):
        await _refresh(hass, entry)
    state = hass.states.get(_eid(hass, "select", "tou_strategy"))
    assert state.state == "balanced" and _writes(fake_powerwall) == ["balanced", "balanced"]
    assert fake_powerwall.tou_strategy == "balanced"
    assert state.attributes["restored_count"] == 1 and state.attributes["last_restored"]
    assert state.attributes["missing_on_powerwall"] is False
    assert "dropped its Time-Based Control strategy setting; restored it to balanced" in caplog.text

    # Changed somewhere else since: that strategy is the one to keep.
    fake_powerwall.tou_strategy = "economic"
    await _refresh(hass, entry)
    assert entry.runtime_data.coordinator.wanted["tou_strategy"] == "economic"


async def test_strategy_never_chosen_here_is_left_alone(hass: HomeAssistant, fake_powerwall) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, V1R)
    fake_powerwall.tou_strategy = None
    await _refresh(hass, entry)
    assert hass.states.get(_eid(hass, "select", "tou_strategy")).state == "unavailable"
    assert _writes(fake_powerwall) == [] and fake_powerwall.tou_strategy is None


async def test_not_written_back_with_the_restore_option_off(hass: HomeAssistant, fake_powerwall) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, V1R, {"restore_export": False})
    await _select(hass, "balanced")
    fake_powerwall.tou_strategy = None
    await _refresh(hass, entry)
    state = hass.states.get(_eid(hass, "select", "tou_strategy"))
    assert state.state == "balanced" and state.attributes["missing_on_powerwall"] is True
    assert _writes(fake_powerwall) == ["balanced"] and state.attributes["restored_count"] == 0


async def test_restore_that_fails_waits_longer(hass: HomeAssistant, fake_powerwall, caplog) -> None:
    fake_powerwall.tou_strategy = "economic"
    entry = await _setup(hass, V1R)
    await _select(hass, "balanced")
    fake_powerwall.tou_strategy = None
    FakePowerwall.config_writes_ok = False
    with caplog.at_level(logging.WARNING):
        await _refresh(hass, entry)
        await _refresh(hass, entry)  # not asked again within the wait
    assert _writes(fake_powerwall) == ["balanced", "balanced"]
    assert "restoring balanced failed, next try in 4 minutes" in caplog.text
    state = hass.states.get(_eid(hass, "select", "tou_strategy"))
    assert state.state == "balanced" and state.attributes["missing_on_powerwall"] is True
