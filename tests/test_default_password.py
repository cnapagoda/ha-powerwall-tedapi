"""2.9.1: a gateway that no longer takes its default customer password says
"default password not supported" (Powerwall 2 gateways since firmware 24.36).
Setup says so and asks for a customer password set in the Tesla One app,
rather than "The gateway refused this password"."""
from __future__ import annotations

import logging
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
import pytest

from custom_components.tesla_tedapi import gateway
from custom_components.tesla_tedapi.const import DOMAIN

PWD = "ABCDE12345"
CUSTOMER = "MyOwnPassword1"
REFUSED = b'{"code":401,"error":"Access denied for resource /api/login/Basic: default password not supported",' \
          b'"message":"Login Error"}'
BAD = b'{"code":401,"error":"bad credentials","message":"Login Error"}'
# The real functions (the autouse fake_gateway fixture replaces them).
REAL_LOGIN = gateway.login
REAL_LOGIN_ANY = gateway.login_any


def _gateway(answers: dict[str, tuple[int, bytes]]):
    """A gateway answering each password it is sent from `answers`; records them."""
    sent: list[str] = []

    def request(host, path, body=None, token=None):
        assert path == "/api/login/Basic"
        sent.append(body["password"])
        return answers.get(body["password"], (401, BAD))

    return sent, patch.multiple(gateway, _request=request, login=REAL_LOGIN)


def test_default_password_refusal_is_told_apart(caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.tesla_tedapi.gateway")
    _, real = _gateway({"12345": (401, REFUSED)})
    with real, pytest.raises(gateway.GatewayDefaultPasswordRefused):
        REAL_LOGIN("h", PWD)
    assert "no longer takes its default password" in caplog.text and PWD not in caplog.text
    _, real = _gateway({})
    with real, pytest.raises(gateway.GatewayPasswordRejected) as err:
        REAL_LOGIN("h", PWD)
    assert not isinstance(err.value, gateway.GatewayDefaultPasswordRefused)


@pytest.mark.parametrize(("answers", "result"), [
    # The last 5 refused as the default, the full password as wrong: the first says more.
    ({"12345": (401, REFUSED)}, gateway.GatewayDefaultPasswordRefused),
    # Both refused as the default.
    ({"12345": (401, REFUSED), PWD: (403, REFUSED)}, gateway.GatewayDefaultPasswordRefused),
    # The full password works.
    ({"12345": (401, REFUSED), PWD: (200, b'{"token": "t"}')}, ("t", True)),
])
def test_full_password_try_keeps_the_default_refusal(answers, result) -> None:
    sent, real = _gateway(answers)
    with real:
        if isinstance(result, tuple):
            assert REAL_LOGIN_ANY("h", PWD) == result
        else:
            with pytest.raises(result):
                REAL_LOGIN_ANY("h", PWD)
    assert sent == ["12345", PWD]


async def _gateway_step(hass: HomeAssistant, host: str, **fields) -> dict:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "gateway"})
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": host, "gw_pwd": PWD, "wifi_host": "", **fields})


async def test_setup_says_the_default_password_is_refused(hass: HomeAssistant, fake_gateway) -> None:
    fake_gateway.default_refused, fake_gateway.customer = True, CUSTOMER
    # On the Powerwall's own Wi-Fi too, the Wi-Fi password connection isn't
    # offered instead: the owner can set a customer password.
    fake_gateway.wifi = PWD
    result = await _gateway_step(hass, "192.168.91.1")
    assert result["step_id"] == "gateway"
    assert result["errors"] == {"gw_pwd": "default_password_refused"}
    assert fake_gateway.wifi_checks == []
    # The customer password set in the Tesla One app logs in.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.92", "gw_pwd": PWD, "wifi_host": "", "customer_password": CUSTOMER})
    assert result["step_id"] == "access"


async def test_default_entered_as_the_customer_password(hass: HomeAssistant, fake_gateway) -> None:
    fake_gateway.default_refused, fake_gateway.customer = True, CUSTOMER
    result = await _gateway_step(hass, "192.168.1.92", customer_password="12345")
    assert result["errors"] == {"customer_password": "default_password_refused"}


async def test_other_refusals_unchanged(hass: HomeAssistant, fake_gateway) -> None:
    fake_gateway.customer = CUSTOMER
    result = await _gateway_step(hass, "192.168.1.92")
    assert result["errors"] == {"gw_pwd": "invalid_gw_pwd"}
