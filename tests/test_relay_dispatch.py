"""2.12.0: battery dispatch for a cloud-only entry that reads the gateway
through Tesla's cloud (cloud relay with a registered key): with the option
"Battery commands through Tesla's cloud", every dispatch and resume goes
through the relay with the key, in the cloud's longer chunks, opening Remote
Service Access when it's off. Max backup comes with it, and going off-grid
has an option of its own: tests/test_relay_commands.py."""
from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest

from custom_components.tesla_tedapi.const import CONF_DISPATCH_CLOUD, DISPATCH_CLOUD_CHUNK_SECONDS, DOMAIN

from .conftest import FakePowerwall, relay
from .test_cloud_only import RELAY, _live, _locals
from .test_dispatch_cloud import _charge_to, _issue, _resume
from .test_storm import _eid, _setup

ON = {"cloud_relay": True, CONF_DISPATCH_CLOUD: True}


async def _relay_entry(hass: HomeAssistant, options: dict | None = None):
    with patch.object(FakePowerwall, "_site_power", _live):
        return await _setup(hass, RELAY, ON if options is None else options)


async def test_every_battery_command_goes_through_the_relay(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _relay_entry(hass)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.relay_dispatch and coordinator.dispatch_supported and not coordinator.local_commands
    assert entry.runtime_data.dispatch is not None and entry.runtime_data.off_grid is None
    reader = _locals()[0]  # the read-only relay the polls use
    with patch.object(FakePowerwall, "_site_power", _live):
        response = await _charge_to(hass)
        assert response["response"]["via"] == "cloud" and response["via_cloud"] is True
        cloud = relay(fake_powerwall, commands=True)
        # Sized for the cloud from the first command; nothing sent read-only.
        assert cloud.dispatches == [(-3000.0, DISPATCH_CLOUD_CHUNK_SECONDS)]
        assert reader.dispatches == []
        # Remote Service Access was off: opened through the cloud straight
        # away (no local connection to try), from the poll's grant reading.
        assert FakePowerwall.remote_service_calls == [("open", 1800, True)]
        assert "remote_service_open" not in coordinator.command_results
        assert coordinator.command_results["remote_service_open_cloud"]["accepted"] == 1
        # No firmware refusal behind it: no repair about one.
        assert _issue(hass, "battery_commands_not_granted", entry) is None
        await _resume(hass)
    assert cloud.resumes == 1 and reader.resumes == 0
    assert FakePowerwall.remote_service_calls[-1] == ("close", 0, True)


async def test_buttons_of_the_commands_that_go_through_the_cloud(hass: HomeAssistant, fake_powerwall) -> None:
    await _relay_entry(hass)
    for key in ("stop_dispatch", "freeze_charge_only", "freeze_discharge_only",
                "start_max_backup", "cancel_max_backup"):
        assert _eid(hass, "button", key) is not None, key
    for key in ("go_off_grid", "reconnect_grid", "delay_calibration"):
        assert _eid(hass, "button", key) is None, key
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "go_off_grid", {"confirm": True}, blocking=True)
    assert err.value.translation_key == "off_grid_needs_v1r"


async def test_without_the_option_there_is_no_dispatch(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _relay_entry(hass, {"cloud_relay": True})
    assert not entry.runtime_data.coordinator.dispatch_supported and entry.runtime_data.dispatch is None
    assert _eid(hass, "button", "stop_dispatch") is None
    with pytest.raises(ServiceValidationError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "dispatch_needs_v1r"


async def test_a_failed_open_is_the_repair(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _relay_entry(hass)
    with patch.object(FakePowerwall, "_site_power", _live), \
            patch.object(FakePowerwall, "open_remote_service_access", side_effect=RuntimeError("refused")), \
            pytest.raises(HomeAssistantError) as err:
        await _charge_to(hass)
    assert err.value.translation_key == "dispatch_cloud_remote_service"
    assert _issue(hass, "remote_service_needed", entry) is not None
    assert relay(fake_powerwall, commands=True).dispatches == []


async def test_option_offered_to_a_cloud_only_entry_with_a_key(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _relay_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    assert CONF_DISPATCH_CLOUD in {str(k) for k in result["data_schema"].schema["dispatch"].schema.schema}
