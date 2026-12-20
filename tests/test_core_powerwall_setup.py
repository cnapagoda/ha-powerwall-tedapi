"""Setup from an entry of Home Assistant's own Powerwall integration (2.13.0):
its address and customer password fill the gateway step; its entry is
disabled at the end only when asked, and never removed."""
from __future__ import annotations

from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.tesla_tedapi.const import DOMAIN

from .conftest import DIN

PWD = "ABCDE12345"
SETUP = "custom_components.tesla_tedapi.async_setup_entry"
HOST = "192.168.1.50"


def _core(hass: HomeAssistant, host: str = HOST, password: object = "12345", unique_id: str | None = DIN.upper(),
          title: str = "Home Energy Gateway", **kwargs: object) -> MockConfigEntry:
    """An entry as Home Assistant's own Powerwall integration stores it."""
    data = {"ip_address": host, **({} if password is None else {"password": password})}
    entry = MockConfigEntry(domain="powerwall", unique_id=unique_id, title=title, data=data, **kwargs)
    entry.add_to_hass(hass)
    return entry


async def _menu(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "user"
    return result


async def _start(hass: HomeAssistant, **form: object):
    """The shortcut chosen and its form sent: the gateway step, prefilled."""
    result = await _menu(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "core_powerwall"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "core_powerwall"
    entry_id = form.pop("core_entry", None) or result["data_schema"]({})["core_entry"]
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"core_entry": entry_id, **form})


def _suggested(result, name: str) -> object:
    field = next(k for k in result["data_schema"].schema if k == name)
    return (field.description or {}).get("suggested_value")


async def _finish_wifi(hass: HomeAssistant, result, host: str = HOST):
    """The gateway password, then the Wi-Fi password connection: an entry."""
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": host, "gw_pwd": PWD, "customer_password": _suggested(result, "customer_password")})
    assert result["step_id"] == "access"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "wifi"})
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "192.168.91.1", "cloud_backup": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return result


async def test_not_offered_without_the_core_integration(hass: HomeAssistant) -> None:
    result = await _menu(hass)
    assert result["menu_options"] == ["gateway", "scan", "cloud_only"]


async def test_offered_first_and_prefills_the_gateway_step(hass: HomeAssistant) -> None:
    core = _core(hass)
    result = await _menu(hass)
    assert result["menu_options"] == ["core_powerwall", "gateway", "scan", "cloud_only"]
    result = await _start(hass)
    assert result["step_id"] == "gateway"
    defaults = result["data_schema"]({"gw_pwd": PWD})
    assert defaults["host"] == HOST
    assert _suggested(result, "customer_password") == "12345"
    # The password is the gateway password's own last 5 characters: the entry
    # doesn't keep it as a customer password of its own.
    result = await _finish_wifi(hass, result)
    assert result["data"]["host"] == "192.168.91.1"
    assert result["data"]["customer_password"] == ""
    # Not asked for: the core entry is left alone.
    assert core.disabled_by is None
    assert hass.config_entries.async_get_entry(core.entry_id) is core


async def test_a_changed_customer_password_is_kept(hass: HomeAssistant, fake_gateway) -> None:
    fake_gateway.customer = "ownersecret"
    _core(hass, password=" ownersecret ")
    result = await _start(hass)
    assert _suggested(result, "customer_password") == "ownersecret"
    result = await _finish_wifi(hass, result)
    assert result["data"]["customer_password"] == "ownersecret"


async def test_entry_without_a_password(hass: HomeAssistant) -> None:
    _core(hass, password=None)
    result = await _start(hass)
    assert result["data_schema"]({"gw_pwd": PWD})["host"] == HOST
    assert not _suggested(result, "customer_password")
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert "customer_password" not in flow._data


async def test_gateways_already_set_up_here_are_left_out(hass: HomeAssistant) -> None:
    _core(hass, host="192.168.1.60", unique_id="OTHER-DIN-1")  # same address as an entry here
    _core(hass, host="192.168.1.61", unique_id=DIN.upper())  # same gateway as an entry here
    _core(hass, host="", unique_id="OTHER-DIN-2")  # no address
    _core(hass, host="192.168.1.62", unique_id="OTHER-DIN-3", source=config_entries.SOURCE_IGNORE)
    MockConfigEntry(domain=DOMAIN, unique_id=DIN, data={"host": "192.168.1.70"}).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, unique_id=None, data={"host": "192.168.1.60"}).add_to_hass(hass)
    result = await _menu(hass)
    assert "core_powerwall" not in result["menu_options"]


async def test_choice_between_two_entries(hass: HomeAssistant) -> None:
    _core(hass, title="House")
    second = _core(hass, host="192.168.1.51", unique_id="OTHER-DIN", title="Shed")
    result = await _menu(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "core_powerwall"})
    selector = result["data_schema"].schema["core_entry"]
    assert [option["label"] for option in selector.config["options"]] == [
        f"House ({HOST})", "Shed (192.168.1.51)"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"core_entry": second.entry_id})
    assert result["data_schema"]({"gw_pwd": PWD})["host"] == "192.168.1.51"


async def test_nothing_left_to_offer_after_the_menu(hass: HomeAssistant) -> None:
    """The gateway was set up here while the menu was open: the plain
    gateway step, with nothing filled in."""
    _core(hass)
    result = await _menu(hass)
    MockConfigEntry(domain=DOMAIN, unique_id=DIN, data={"host": HOST}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "core_powerwall"})
    assert result["step_id"] == "gateway"
    assert result["data_schema"]({"gw_pwd": PWD})["host"] == ""
    assert not _suggested(result, "customer_password")


async def test_disabled_when_asked(hass: HomeAssistant) -> None:
    core = _core(hass)
    result = await _start(hass, disable_core=True)
    result = await _finish_wifi(hass, result)
    assert core.disabled_by is config_entries.ConfigEntryDisabler.USER
    # Disabled, never removed.
    assert hass.config_entries.async_get_entry(core.entry_id) is core


async def test_not_disabled_for_another_gateway(hass: HomeAssistant) -> None:
    """The address was changed on the gateway step to a gateway that isn't
    the core entry's: that entry is left alone."""
    core = _core(hass, unique_id="OTHER-DIN")
    result = await _start(hass, disable_core=True)
    await _finish_wifi(hass, result, host="192.168.1.99")
    assert core.disabled_by is None


async def test_disabled_when_the_gateway_moved(hass: HomeAssistant) -> None:
    """Another address, the same gateway (its DIN): still the core entry's."""
    core = _core(hass, host="192.168.1.40")
    result = await _start(hass, disable_core=True)
    await _finish_wifi(hass, result, host="192.168.1.99")
    assert core.disabled_by is config_entries.ConfigEntryDisabler.USER


async def test_entry_disabled_meanwhile(hass: HomeAssistant) -> None:
    core = _core(hass)
    result = await _start(hass, disable_core=True)
    await hass.config_entries.async_set_disabled_by(core.entry_id, config_entries.ConfigEntryDisabler.USER)
    with patch.object(hass.config_entries, "async_set_disabled_by") as disable:
        await _finish_wifi(hass, result)
    disable.assert_not_called()


async def test_entry_removed_meanwhile(hass: HomeAssistant) -> None:
    _core(hass)
    result = await _start(hass, disable_core=True)
    flow = hass.config_entries.flow._progress[result["flow_id"]]
    flow._core_disable = ("removed-entry", HOST)
    with patch.object(hass.config_entries, "async_set_disabled_by") as disable:
        result = await _finish_wifi(hass, result)
    disable.assert_not_called()
    assert result["result"].unique_id == DIN


async def test_a_failed_disable_does_not_stop_setup(hass: HomeAssistant, caplog) -> None:
    core = _core(hass)
    result = await _start(hass, disable_core=True)
    with patch.object(hass.config_entries, "async_set_disabled_by", side_effect=HomeAssistantError("busy")):
        result = await _finish_wifi(hass, result)
    assert result["result"].unique_id == DIN
    assert core.disabled_by is None
    assert "could not be disabled: busy" in caplog.text
    assert "12345" not in caplog.text
