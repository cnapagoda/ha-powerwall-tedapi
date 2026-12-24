"""2.12.0: max backup and going off-grid for a cloud-only entry that reads
the gateway through Tesla's cloud (cloud relay with a registered key).

Max backup comes with the option "Battery commands through Tesla's cloud".
Going off-grid has an option of its own, off by default, because the
reconnect at the end of a run then depends on Tesla's cloud. Both are sent
as they are; Remote Service Access is opened only when the gateway answers
that it's off (code 21)."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
import time
from unittest.mock import patch

from aiopytedapi import GatewayRejectedError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.tesla_tedapi import reloads_on_update
from custom_components.tesla_tedapi.const import CONF_CLOUD_RELAY, CONF_DISPATCH_CLOUD, CONF_OFF_GRID_CLOUD, DOMAIN
from custom_components.tesla_tedapi.diagnostics import async_get_config_entry_diagnostics

from .conftest import FakePowerwall, relay
from .test_cloud_only import RELAY, _live, _locals
from .test_dispatch_cloud import REMOTE_OFF, _issue
from .test_off_grid import _go, _grid_attrs
from .test_storm import V1R, _eid, _refresh, _setup

DISPATCH = {CONF_CLOUD_RELAY: True, CONF_DISPATCH_CLOUD: True}
OFF_GRID = {CONF_CLOUD_RELAY: True, CONF_OFF_GRID_CLOUD: True}
MAX_BACKUP_BUTTONS = ("start_max_backup", "cancel_max_backup")
OFF_GRID_BUTTONS = ("go_off_grid", "reconnect_grid")


@pytest.fixture(autouse=True)
def cloud_live() -> Iterator[None]:
    """Tesla's live status answers, as the cloud-only polls expect."""
    with patch.object(FakePowerwall, "_site_power", _live):
        yield


def _sent(fake) -> list:
    """What went through the relay that may send commands."""
    commands = relay(fake, commands=True)
    return commands.writes if commands is not None else []


def _reader() -> FakePowerwall:
    return _locals()[0]  # the read-only relay the polls use


# -- max backup ------------------------------------------------------------------


async def test_max_backup_goes_through_the_relay(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, DISPATCH)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.max_backup_supported and not coordinator.local_commands
    assert not coordinator.off_grid_supported and entry.runtime_data.off_grid is None
    sensor = _eid(hass, "binary_sensor", "backup_event")
    assert hass.states.get(sensor).state == "off"
    for key in MAX_BACKUP_BUTTONS:
        assert _eid(hass, "button", key) is not None, key
    for key in (*OFF_GRID_BUTTONS, "delay_calibration"):
        assert _eid(hass, "button", key) is None, key
    # The curtailment flag is written over the signed connection only.
    assert _eid(hass, "switch", "solar_curtailment") is None

    await hass.services.async_call(DOMAIN, "start_max_backup", {"duration_minutes": 60}, blocking=True)
    await hass.async_block_till_done()
    assert _sent(fake_powerwall) == [("max_backup", 3600)]
    assert _reader().writes == []  # nothing sent read-only
    assert hass.states.get(sensor).state == "on"
    # The gateway takes it from Tesla as it is: Remote Service Access stays off.
    assert FakePowerwall.remote_service_calls == []
    assert coordinator.command_results["max_backup_start_cloud"]["accepted"] == 1
    assert "max_backup_start" not in coordinator.command_results

    await hass.services.async_call("button", "press", {"entity_id": _eid(hass, "button", "cancel_max_backup")},
                                   blocking=True)
    await hass.async_block_till_done()
    assert _sent(fake_powerwall)[-1] == ("max_backup", None)
    assert hass.states.get(sensor).state == "off"
    assert coordinator.command_results["max_backup_cancel_cloud"]["accepted"] == 1
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["cloud_relay_commands"] == {"dispatch": True, "max_backup": True, "off_grid": False}


async def test_max_backup_opens_remote_service_access_when_the_gateway_asks(hass: HomeAssistant,
                                                                           fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, DISPATCH)
    coordinator = entry.runtime_data.coordinator
    with patch.object(FakePowerwall, "schedule_max_backup", side_effect=[REMOTE_OFF, True]) as schedule:
        await hass.services.async_call(DOMAIN, "start_max_backup", {"duration_minutes": 60}, blocking=True)
        await hass.async_block_till_done()
    assert schedule.call_count == 2
    # Opened through the cloud (no local connection), then sent once more.
    assert FakePowerwall.remote_service_calls == [("open", 1800, True)]
    results = coordinator.command_results["max_backup_start_cloud"]
    assert results["not_accepted"] == 1 and results["last_not_accepted"]["code"] == 21
    assert results["accepted"] == 1
    assert _issue(hass, "remote_service_needed", entry) is None
    # Nothing of ours needs the window any more: closed after a later read.
    coordinator._dispatch_sent_at = time.monotonic() - 3600
    await _refresh(hass, entry)
    assert FakePowerwall.remote_service_calls[-1] == ("close", 0, True)


async def test_max_backup_with_remote_service_access_still_off_is_the_repair(hass: HomeAssistant,
                                                                            fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, DISPATCH)
    with patch.object(FakePowerwall, "cancel_max_backup", side_effect=REMOTE_OFF) as cancel, \
            pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "cancel_max_backup", {}, blocking=True)
    assert err.value.translation_key == "dispatch_cloud_remote_service"
    assert cancel.call_count == 2
    assert _issue(hass, "remote_service_needed", entry) is not None
    assert entry.runtime_data.coordinator.command_results["max_backup_cancel_cloud"]["not_accepted"] == 2


async def test_max_backup_refused_for_another_reason(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, DISPATCH)
    refusal = GatewayRejectedError(7, "authorized client: operation not granted")
    for raised in (refusal, [REMOTE_OFF, refusal]):
        FakePowerwall.remote_service["isEnabled"] = False
        with patch.object(FakePowerwall, "schedule_max_backup", side_effect=raised), \
                pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(DOMAIN, "start_max_backup", {"duration_minutes": 60}, blocking=True)
        assert err.value.translation_key == "backup_event_refused"
    assert _issue(hass, "remote_service_needed", entry) is None
    assert _sent(fake_powerwall) == []


async def test_no_max_backup_without_the_battery_commands_option(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, {CONF_CLOUD_RELAY: True})
    assert not entry.runtime_data.coordinator.max_backup_supported
    assert _eid(hass, "binary_sensor", "backup_event") is None
    for key in MAX_BACKUP_BUTTONS:
        assert _eid(hass, "button", key) is None, key
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "start_max_backup", {"duration_minutes": 60}, blocking=True)
    assert err.value.translation_key == "max_backup_needs_v1r"
    # Past the action's check too, nothing is sent.
    with pytest.raises(HomeAssistantError) as refused:
        await entry.runtime_data.coordinator.async_max_backup(60)
    assert refused.value.translation_key == "max_backup_needs_v1r"
    assert _reader().writes == []


async def test_the_battery_commands_option_reloads_a_cloud_only_entry(hass: HomeAssistant, fake_powerwall) -> None:
    """It makes the dispatch session, the max backup and their buttons there;
    on a signed connection it's applied in place."""
    entry = await _setup(hass, RELAY, DISPATCH)
    assert reloads_on_update(entry, entry.data, {**entry.options, CONF_DISPATCH_CLOUD: False})
    with patch.object(hass.config_entries, "async_reload") as reload:
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_DISPATCH_CLOUD: False})
        await hass.async_block_till_done()
    reload.assert_called_once_with(entry.entry_id)
    await hass.config_entries.async_unload(entry.entry_id)

    signed = await _setup(hass, V1R)
    assert not reloads_on_update(signed, signed.data, {**signed.options, CONF_DISPATCH_CLOUD: True})


# -- going off-grid --------------------------------------------------------------


async def test_off_grid_needs_its_own_option(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, DISPATCH)
    assert entry.runtime_data.off_grid is None
    for key in OFF_GRID_BUTTONS:
        assert _eid(hass, "button", key) is None, key
    with pytest.raises(ServiceValidationError) as err:
        await _go(hass)
    assert err.value.translation_key == "off_grid_needs_v1r"
    # Past the action's check too, nothing is sent.
    with pytest.raises(HomeAssistantError) as refused:
        await entry.runtime_data.coordinator.async_send_island(True)
    assert refused.value.translation_key == "off_grid_needs_v1r"
    assert _reader().writes == [] and _sent(fake_powerwall) == []


async def test_go_off_grid_and_reconnect_through_the_relay(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, OFF_GRID)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.relay_off_grid and coordinator.off_grid_supported and not coordinator.local_commands
    # Its own option: no battery dispatch or max backup with it.
    assert entry.runtime_data.dispatch is None and not coordinator.max_backup_supported
    registry_buttons = {key: _eid(hass, "button", key) for key in (*OFF_GRID_BUTTONS, *MAX_BACKUP_BUTTONS)}
    assert registry_buttons["reconnect_grid"] is not None
    assert registry_buttons["start_max_backup"] is None and registry_buttons["cancel_max_backup"] is None

    response = await _go(hass, duration_minutes=60)
    await hass.async_block_till_done()
    assert _sent(fake_powerwall) == [("island", 6)]
    assert _reader().writes == []
    assert response["grid_status"] == "DOWN"
    assert _grid_attrs(hass)["off_grid_run"] is True and _grid_attrs(hass)["reconnect_at"] is not None
    assert FakePowerwall.remote_service_calls == []
    assert coordinator.command_results["go_off_grid_cloud"]["accepted"] == 1

    response = await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True, return_response=True)
    await hass.async_block_till_done()
    assert response["grid_status"] == "SYNCING"
    assert _sent(fake_powerwall)[-1] == ("island", 1)
    assert _grid_attrs(hass)["off_grid_run"] is False
    assert coordinator.command_results["reconnect_grid_cloud"]["accepted"] == 1
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["cloud_relay_commands"] == {"dispatch": False, "max_backup": False, "off_grid": True}


async def test_go_off_grid_with_remote_service_access_off(hass: HomeAssistant, fake_powerwall) -> None:
    """The gateway answers that the access is off: opened, and sent again.
    If it still says so, the command fails with the repair and no run."""
    entry = await _setup(hass, RELAY, OFF_GRID)
    real = FakePowerwall.go_off_grid
    calls: list[bool] = []

    def once_refused(self, confirm=False):
        calls.append(confirm)
        if len(calls) == 1:
            raise REMOTE_OFF
        return real(self, confirm=confirm)

    with patch.object(FakePowerwall, "go_off_grid", once_refused):
        response = await _go(hass, duration_minutes=60)
    assert len(calls) == 2 and response["grid_status"] == "DOWN"
    assert FakePowerwall.remote_service_calls == [("open", 1800, True)]
    await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True)
    await hass.async_block_till_done()

    FakePowerwall.grid = "UP"
    await _refresh(hass, entry)
    with patch.object(FakePowerwall, "go_off_grid", side_effect=REMOTE_OFF), \
            pytest.raises(HomeAssistantError) as err:
        await _go(hass)
    assert err.value.translation_key == "dispatch_cloud_remote_service"
    assert _issue(hass, "remote_service_needed", entry) is not None
    session = entry.runtime_data.off_grid
    assert session.state is None and not session.intentional


async def test_no_curtailment_runs_through_the_cloud(hass: HomeAssistant, fake_powerwall) -> None:
    await _setup(hass, RELAY, OFF_GRID)
    with pytest.raises(ServiceValidationError) as err:
        await _go(hass, curtailment=True)
    assert err.value.translation_key == "off_grid_curtailment_needs_v1r"
    assert _sent(fake_powerwall) == []


async def test_a_failed_reconnect_is_tried_again_without_waiting_for_a_poll(hass: HomeAssistant,
                                                                           fake_powerwall) -> None:
    """Polls through Tesla's cloud are 5 minutes apart: the retry has its
    own timer."""
    entry = await _setup(hass, RELAY, OFF_GRID)
    await _go(hass, duration_minutes=30)
    session = entry.runtime_data.off_grid
    issue_id = f"off_grid_reconnect_failed_{entry.entry_id}"
    fake_powerwall.contactor_answers = False
    with patch("custom_components.tesla_tedapi.off_grid.RECONNECT_RETRY_SECONDS", 0):
        session.state.ends = dt_util.utcnow() - timedelta(seconds=1)
        session._check()
        await hass.async_block_till_done()
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
        assert session.state is not None

        fake_powerwall.contactor_answers = True
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
        await hass.async_block_till_done()
    assert session.state is None and session.last_end_reason == "completed"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert _sent(fake_powerwall)[-1] == ("island", 1)


async def test_options_keep_what_reconnects_the_house_during_a_run(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, RELAY, OFF_GRID)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    advanced = {str(key) for key in result["data_schema"].schema["advanced"].schema.schema}
    assert {CONF_CLOUD_RELAY, CONF_OFF_GRID_CLOUD} <= advanced

    await _go(hass, duration_minutes=60)

    def form(**options: bool) -> dict:
        return {"general": {}, "alerts": {}, "dispatch": {}, "advanced": {**OFF_GRID, **options}}

    for off in (CONF_OFF_GRID_CLOUD, CONF_CLOUD_RELAY):
        result = await hass.config_entries.options.async_configure(result["flow_id"], form(**{off: False}))
        assert result["type"] == "form" and result["errors"] == {"base": "off_grid_cloud_run_on"}, off
    assert entry.options[CONF_OFF_GRID_CLOUD] is True

    await hass.services.async_call(DOMAIN, "reconnect_grid", {}, blocking=True)
    await hass.async_block_till_done()
    with patch.object(hass.config_entries, "async_reload"):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], form(**{CONF_OFF_GRID_CLOUD: False}))
        await hass.async_block_till_done()
    assert result["type"] == "create_entry" and entry.options[CONF_OFF_GRID_CLOUD] is False


async def test_the_option_is_for_a_cloud_only_entry_with_a_key(hass: HomeAssistant, fake_powerwall) -> None:
    entry = await _setup(hass, V1R)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    section = result["data_schema"].schema.get("advanced") or result["data_schema"].schema["advanced_no_cloud"]
    assert CONF_OFF_GRID_CLOUD not in {str(key) for key in section.schema.schema}
    # Set by hand on a signed entry, it changes nothing: commands stay local.
    assert not entry.runtime_data.coordinator.relay_off_grid


async def test_no_black_start_through_the_relay(hass: HomeAssistant, fake_powerwall) -> None:
    """Not tested on hardware: only to the gateway itself."""
    entry = await _setup(hass, RELAY, OFF_GRID)
    with pytest.raises(ServiceValidationError) as err:
        await _go(hass, black_start=True)
    assert err.value.translation_key == "black_start_needs_local"
    with pytest.raises(HomeAssistantError) as refused:
        await entry.runtime_data.coordinator.async_send_black_start()
    assert refused.value.translation_key == "black_start_needs_local"
    assert _sent(fake_powerwall) == [] and _reader().writes == []
