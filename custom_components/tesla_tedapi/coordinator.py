"""Data coordinator for the Tesla Powerwall TEDAPI integration.

Readings come from the gateway over the local network. Settings are written to
the gateway when the connection is signed (v1r) and to the Tesla cloud as a
backup: a Tesla account linked here (Owner API), a Fleet API sign-in made here
(Tesla Fleet or Teslemetry), or both in the chosen order."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import functools
import logging
import math
import os
import threading
import time
from typing import TYPE_CHECKING, Any, TypeGuard

from aiopytedapi import (
    BatteryInventory,
    CustomerLoginRequiredError,
    GatewayAuthError,
    GatewayRejectedError,
    KeyNotAuthorizedError,
    NotSupportedError,
    SiteLimits,
    TedapiError,
    UnitRole,
    split_din,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import gateway, phases as phases_mod, tariff as tariff_mod, tesla_cloud
from .alerts import (
    GRID_ALERTS,
    HELD_FOR,
    REQUESTED_ISLAND_ALERT,
    SEVERITY_FAULT,
    AlertChange,
    AlertTracker,
    CalibrationTracker,
    describe,
    forced_discharge,
    level,
    problem_after,
    strong_export,
    summary,
)
from .battery_net import NetBatteryEnergy
from .client import LocalPowerwall, RelayPowerwall, local_kwargs
from .cloud import (
    APP_FIGURE_KINDS,
    CloudBackend,
    OwnerBackup,
    energy_history,
    history_day,
    history_totals,
    island_status,
    live_grid_status,
    live_readings,
    live_time,
    nameplate_readings,
    outage_history,
    wall_connectors,
)
from .cloud_energy import CATCH_UP_DAYS, CloudEnergy
from .const import (
    APP_FIGURES,
    APP_HIDDEN_PCT,
    AUTH_FILE,
    BACKEND_FLEET,
    BACKEND_OWNER,
    BACKUP_EVENTS_SECONDS,
    CLOUD_APP_FIGURES_SECONDS,
    CLOUD_APP_YESTERDAY_SECONDS,
    CLOUD_AUTH_FAILURES,
    CLOUD_BACKUP_TIME_SECONDS,
    CLOUD_CACHE_SECONDS,
    CLOUD_CHARGING_SECONDS,
    CLOUD_CHECK_SECONDS,
    CLOUD_CHOICES,
    CLOUD_GRID_RETRY_SECONDS,
    CLOUD_HISTORY_SECONDS,
    CLOUD_LIVE_SECONDS_FLEET,
    CLOUD_OUTAGES_SECONDS,
    CLOUD_RELAY_SECONDS,
    CLOUD_RESERVE_CAP,
    CLOUD_RETRY_SECONDS,
    CLOUD_VERIFY_SECONDS,
    CLOUD_VERIFY_TIMEOUT_SECONDS,
    CONF_CLOUD_READINGS,
    CONF_CLOUD_RELAY,
    CONF_CONNECTION_MODE,
    CONF_CUSTOMER_LOGIN,
    CONF_CUSTOMER_PASSWORD,
    CONF_DISPATCH_CLOUD,
    CONF_FLEET_PROVIDER,
    CONF_FLEET_SITE_ID,
    CONF_FULL_PASSWORD_LOGIN,
    CONF_GW_PWD,
    CONF_HIDE_FOLLOWER_ISSUE,
    CONF_HOST,
    CONF_OFF_GRID_CLOUD,
    CONF_OWNERS_AUTHPATH,
    CONF_OWNERS_EMAIL,
    CONF_POWER_INTERVAL,
    CONF_PROBLEM_MINUTES,
    CONF_RESTORE_EXPORT,
    CONF_RSA_KEY_PATH,
    CONF_SCAN_INTERVAL,
    CONF_SITE_ID,
    CONF_TESLA_TARIFF,
    CONF_UNIT_DEVICES,
    CONF_WIFI_HOST,
    DEFAULT_HOST_WIFI,
    DEFAULT_PROBLEM_MINUTES,
    DEFAULT_SCAN_INTERVAL,
    DISPATCH_CLOUD_CHUNK_SECONDS,
    DOMAIN,
    DROPPABLE_SETTINGS,
    ENERGY_RESET_FRACTION,
    ENERGY_RESET_POLLS,
    EVENT_CALIBRATION,
    EVENT_FIRMWARE_UPDATED,
    EVENT_GRID_OUTAGE,
    GATEWAY_NOT_GRANTED,
    GATEWAY_REMOTE_ACCESS_DISABLED,
    KEY_REFUSED_POLLS,
    MIN_POWER_INTERVAL,
    MODE_CLOUD,
    MODE_V1R,
    MODE_WIFI,
    OWNER_EXTRAS_SECONDS,
    PASSWORD_REFUSED_POLLS,
    PATH_CLOUD,
    PATH_NONE,
    PATH_RELAY,
    PATH_SIGNED,
    PATH_WIFI_FALLBACK,
    PATH_WIFI_PASSWORD,
    REAUTH_KEY_REFUSED,
    REMOTE_SERVICE_FRESH_SECONDS,
    REMOTE_SERVICE_OPEN_SECONDS,
    REMOTE_SERVICE_REOPEN_SECONDS,
    REMOTE_SERVICE_SECONDS,
    RESTORE_MAX_SECONDS,
    RESTORE_MIN_SECONDS,
    SOLAR_CURTAILMENT_KEY,
    TARIFF_PENDING_MAX,
    TARIFF_PENDING_SECONDS,
    TARIFF_READBACK_ONCE_SECONDS,
    TARIFF_READBACK_WAITS,
    TARIFF_SECONDS,
    TOU_STRATEGY,
    VPP_EDGE_RETRY_SECONDS,
    VPP_EDGE_SECONDS,
    VPP_ENROLLED_SECONDS,
    VPP_SECONDS,
    YESTERDAY_FIGURES,
    app_soc,
    cloud_choice,
)
from .daily import DailyEnergy, GridCheck
from .extras import GatewayExtras, component_key, remote_service, site_details, site_health
from .firmware import FirmwareTracker, split_version
from .fleet import FleetBackup, FleetTimeout, entry_api, provider_label
from .flows import EnergyFlows
from .outages import OutageTracker
from .privacy import scrub
from .readtimes import ReadTimes, is_timeout
from .texts import texts as shared_texts
from .vpp import vpp_edge, vpp_status
from .wear import CapacityDrops, CapacityTrend

if TYPE_CHECKING:
    from .dispatch import DispatchSession
    from .off_grid import OffGridSession

_LOGGER = logging.getLogger(__name__)


@dataclass
class CloudWrite:
    """A change sent through a cloud backup, read back until it shows."""

    what: str
    wanted: Any
    backend: str
    check_at: float
    give_up_at: float


def _same(key: str, a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if key == "reserve":
        return round(float(a)) == round(float(b))
    if key == "grid_charging":
        return bool(a) == bool(b)
    return str(a) == str(b)

CONTROL_KEYS = ("operation_mode", "reserve", "grid_charging", "grid_export")
# What a fast poll reads (TedapiCoordinator._fetch_live).
LIVE_KEYS = ("solar_power", "battery_power", "grid_power", "home_power", "battery_soe", "battery_level",
             "grid_status")

# Lifetime meter counters (Wh) from /api/meters/aggregates: key -> (section, field).
ENERGY_COUNTERS: dict[str, tuple[str, str]] = {
    "grid_energy_imported": ("site", "energy_imported"),
    "grid_energy_exported": ("site", "energy_exported"),
    "battery_energy_charged": ("battery", "energy_imported"),
    "battery_energy_discharged": ("battery", "energy_exported"),
    "solar_energy_produced": ("solar", "energy_exported"),
    "home_energy_consumed": ("load", "energy_imported"),
}

# Polls a follower Powerwall 3 may be missing before the repair is raised.
FOLLOWER_MISSING_POLLS = 10
# The Wi-Fi fallback address is checked this often (s), in the background, and
# a repair raised once it hasn't answered for WIFI_FALLBACK_DOWN_SECONDS.
WIFI_FALLBACK_CHECK_SECONDS = 1800
WIFI_FALLBACK_DOWN_SECONDS = 3600
# Battery pack part numbers -> friendly names (TEPOD vitals blocks). Packs of
# the same model are told apart by name_packs.
PACK_NAMES = {"1707000": "Powerwall 3", "1807000": "Expansion Pack"}
# Part numbers that name the system's model, from the gateway's DIN or a
# battery pack (a Powerwall 3 is its own gateway). Anything else is shown as
# "Powerwall".
MODELS = {"1707000": "Powerwall 3"}
DEFAULT_MODEL = "Powerwall"


def detect_model(din: str | None, packs: dict[str, dict[str, Any]] | None) -> str:
    """The model for the device page, from the DIN's part number or a pack's."""
    parts = [(din or "").split("--")[0]] + [str(p.get("part_number") or "") for p in (packs or {}).values()]
    for part in parts:
        model = MODELS.get(part.split("-")[0])
        if model:
            return model
    return DEFAULT_MODEL


def model_id(din: str | None) -> str | None:
    """The gateway's part number from its DIN ("1707000-11-J--TG1..." ->
    "1707000-11-J")."""
    part = (din or "").split("--")[0]
    return part if part and part != din else None


def _leader_first(names: list[str], din: str | None) -> list[str]:
    """Vitals block names with the leader's first (the Powerwall whose serial
    is in the gateway's DIN), the others in the order given.

    A follower Powerwall 3 comes and goes from the readings (it is read over
    the Powerwall's Wi-Fi, which the client backs off from after a failure).
    With the leader first, the unnumbered entities (Fan A, solar input A, grid
    voltage) always belong to the same Powerwall."""
    serial = str(din or "").split("--")[-1]
    if not serial:
        return names
    return sorted(names, key=lambda name: name.split("--")[-1] != serial)  # stable


def _extract_pinv_value(vitals: dict[str, Any], *keys: str, din: str | None = None) -> float | None:
    """First matching key from the PINV/TEPINV inverter blocks in vitals,
    the leader's block first."""
    names = [name for name, block in (vitals or {}).items()
             if ("PINV" in name or "TEPINV" in name) and isinstance(block, dict)]
    for name in _leader_first(names, din):
        for k in keys:
            val = vitals[name].get(k)
            if val is not None:
                return round(float(val), 2)
    return None


def _extract_follower_inverter_temps(vitals: dict[str, Any], din: str | None = None) -> dict[str, dict[str, Any]]:
    """Ambient and heatsink temperature of each further Powerwall 3 inverter
    (TEPINV blocks), numbered like their fans: {"2": {"ambient", "heatsink"}}.
    The leader's are inverter_ambient_temp and inverter_heatsink_temp."""

    def num(v: Any) -> float | None:
        return round(float(v), 2) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    names = [k for k in sorted(vitals or {}) if k.split("--")[0] == "TEPINV" and isinstance(vitals[k], dict)]
    temps: dict[str, dict[str, Any]] = {}
    for index, name in enumerate(_leader_first(names, din), start=1):
        values = {"ambient": num(vitals[name].get("PCH_AmbientTemp")),
                  "heatsink": num(vitals[name].get("PCH_heatsinkTemp"))}
        if index > 1 and any(v is not None for v in values.values()):
            temps[str(index)] = values
    return temps


def _is_number(value: Any) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _instant_power(aggregates: dict[str, Any], section: str) -> float | None:
    """One power reading (W) from the gateway's meters, or None when they
    didn't report it.

    The client's power() starts every reading at 0.0 and keeps that when the
    meters payload is missing or incomplete, so a failed read looks like a
    real 0 W. Reading the one meters payload directly also means the power
    and the energy counters always come from the same read."""
    measured = aggregates.get(section)
    if not isinstance(measured, dict) or not _is_number(measured.get("instant_power")):
        return None
    return round(float(measured["instant_power"]), 1)


def _home_power(aggregates: dict[str, Any]) -> float | None:
    """Home power, never below 0 W: the gateway's load reading dips below
    zero for a moment now and then, and a home can't use negative power
    (the energy flows already took it as 0)."""
    value = _instant_power(aggregates, "load")
    return max(0.0, value) if value is not None else None


STRING_LETTERS = "ABCDEF"


def _extract_strings(vitals: dict[str, Any], din: str | None = None) -> dict[str, dict[str, Any]]:
    """Per-MPPT solar input (Powerwall 3 built-in inverter) from the PVAC vitals
    blocks: {"A": {"voltage", "current", "power", "state"}, ...}. With several
    inverters the leader's come first and the later ones are numbered ("2A")."""

    def num(v: Any, digits: int) -> float | None:
        return round(float(v), digits) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    strings: dict[str, dict[str, Any]] = {}
    blocks = _leader_first(
        sorted(k for k, v in (vitals or {}).items() if k.split("--")[0] == "PVAC" and isinstance(v, dict)), din)
    for index, device_key in enumerate(blocks, start=1):
        d = vitals[device_key]
        for letter in STRING_LETTERS:
            values = {
                "voltage": num(d.get(f"PVAC_PVMeasuredVoltage_{letter}"), 1),
                "current": num(d.get(f"PVAC_PVCurrent_{letter}"), 2),
                "power": num(d.get(f"PVAC_PVMeasuredPower_{letter}"), 0),
                "state": d.get(f"PVAC_PvState_{letter}"),
            }
            if any(v is not None for v in values.values()):
                strings[letter if index == 1 else f"{index}{letter}"] = values
    return strings


def _extract_fans(vitals: dict[str, Any], din: str | None = None) -> dict[str, dict[str, Any]]:
    """Inverter fan speeds (RPM): fans A and B of each Powerwall 3 inverter
    (TEPINV blocks, with the drive duty in %), or one fan per Powerwall 2
    inverter (PVAC blocks, with the target speed). The leader's fans come
    first; fans of later inverters are numbered like the solar inputs ("2A",
    "2")."""

    def num(v: Any) -> float | None:
        return round(float(v), 1) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def blocks(prefix: str) -> list[dict[str, Any]]:
        names = [k for k in sorted(vitals or {}) if k.split("--")[0] == prefix and isinstance(vitals[k], dict)]
        return [vitals[k] for k in _leader_first(names, din)]

    fans: dict[str, dict[str, Any]] = {}
    for index, d in enumerate(blocks("TEPINV"), start=1):
        for letter in "AB":
            rpm = num(d.get(f"PCH_FanSpeed_{letter}"))
            if rpm is not None:
                fans[letter if index == 1 else f"{index}{letter}"] = {
                    "rpm": rpm, "duty": num(d.get(f"PCH_FanDuty_{letter}"))}
    if fans:
        return fans
    for index, d in enumerate(blocks("PVAC"), start=1):
        rpm = num(d.get("PVAC_Fan_Speed_Actual_RPM"))
        if rpm is not None:
            fans[str(index)] = {"rpm": rpm, "target_rpm": num(d.get("PVAC_Fan_Speed_Target_RPM"))}
    return fans


def unit_serials(vitals: dict[str, Any], din: str | None = None) -> dict[str, str]:
    """The serial number of the Powerwall each per-unit reading comes from,
    keyed like the entities that show it: "string_2A", "fan_A", "fan_2",
    "inverter" (the leader's temperatures) and "inverter_2". Numbered exactly
    as _extract_strings, _extract_fans and _extract_follower_inverter_temps
    number them. A Powerwall 3's inverter, solar and pack blocks share its
    serial number, so this puts them on the same unit (#24)."""

    def names(prefix: str) -> list[str]:
        return _leader_first(
            [k for k in sorted(vitals or {}) if k.split("--")[0] == prefix and isinstance(vitals[k], dict)], din)

    serials: dict[str, str] = {}
    for index, name in enumerate(names("PVAC"), start=1):
        serial = name.split("--")[-1]
        for letter in STRING_LETTERS:
            serials[f"string_{letter if index == 1 else f'{index}{letter}'}"] = serial
        serials[f"fan_{index}"] = serial  # a Powerwall 2 inverter's fan
    for index, name in enumerate(names("TEPINV"), start=1):
        serial = name.split("--")[-1]
        for letter in "AB":
            serials[f"fan_{letter if index == 1 else f'{index}{letter}'}"] = serial
        serials["inverter" if index == 1 else f"inverter_{index}"] = serial
    return serials


def _key_refused(pw: Any) -> bool | None:
    """Whether the gateway refused the signed client's key in a call:
    unknown, or registered but not yet confirmed. None without a client.
    A gateway that doesn't answer isn't a refused key and mustn't ask for
    new access."""
    return None if pw is None else bool(getattr(pw, "key_refused", False))


# The settings the gateway last reported, kept for the Connection path sensor.
# The grid states the gateway reports.
GATEWAY_GRID_STATUSES = ("UP", "DOWN", "SYNCING")
LAST_KNOWN_SETTINGS = ("operation_mode", "backup_reserve", "grid_charging", "grid_export", "read_at")


class WrongGateway(Exception):
    """The gateway at the entry's address is another Powerwall (its DIN isn't
    the entry's): a second site, or an address handed to another device."""


NOT_GRANTED_KEY = "battery_commands_not_granted"
# Tesla's cloud couldn't pass a battery command to the gateway: Remote Service
# Access is off in the Tesla app.
REMOTE_SERVICE_KEY = "dispatch_cloud_remote_service"


def _not_granted(err: Exception) -> TypeGuard[GatewayRejectedError]:
    """The gateway refused a command its firmware doesn't let this key send
    (#52), as opposed to one it couldn't carry out."""
    return isinstance(err, GatewayRejectedError) and err.code == GATEWAY_NOT_GRANTED


def _lan_failed(pw: Any) -> bool:
    """Whether the signed client has failed over to the Wi-Fi fallback
    address (the home-network address stopped answering)."""
    return bool(getattr(pw, "lan_failed", False))


def battery_inventory(config: dict[str, Any] | None, din: str | None) -> BatteryInventory | None:
    """The site's Powerwalls and expansion packs as the gateway's config
    lists them, each with its role (the Powerwall that is the gateway, a
    follower, a Powerwall behind a separate gateway, an expansion pack), also
    those missing from the readings. None when the config can't be read."""
    if not isinstance(config, dict):
        return None
    try:
        return BatteryInventory.from_payloads(config, gateway_din=din)
    except (TypeError, AttributeError):  # battery_blocks isn't a list of units
        return None


def _model_name(part: str, serial: str) -> str:
    """A pack's name before name_packs tells two of a model apart."""
    return PACK_NAMES.get(part.split("-", maxsplit=1)[0], f"Battery {serial[-4:]}")


def _follower_stubs(inventory: BatteryInventory | None) -> dict[str, dict[str, Any]]:
    """The follower Powerwalls and their expansion packs in the gateway's
    config, by serial number: what a pack says about itself without its
    readings. The signed connection reads them over the Wi-Fi fallback only."""
    units: dict[str, dict[str, Any]] = {}
    if inventory is None:
        return units
    for follower in inventory.powerwalls:
        if follower.role is not UnitRole.FOLLOWER:
            continue
        for unit in (follower, *inventory.expansions_of(follower)):
            if unit.serial:
                part = unit.part_number or ""
                units[unit.serial] = {"name": _model_name(part, unit.serial), "part_number": part,
                                      "role": unit.role.value,
                                      "powerwall": None if unit.is_powerwall else follower.serial}
    return units


def name_units(packs: dict[str, dict[str, Any]], followers: dict[str, dict[str, Any]], vitals: dict[str, Any],
               names: dict[str, str], *, din: str | None, count: int | None = None) -> dict[str, dict[str, Any]]:
    """Name the packs (see name_packs) and, with them, the followers of the
    gateway's config that aren't in this reading: a follower has its name,
    and its place in the numbering, before it is first read.

    Returns the followers that have a name, each with `read`: whether it is
    in this reading, None when the reading has no Powerwall 3 at all (the
    vitals read failed: that says nothing about the followers). A follower
    isn't named before the leader is, so the leader's name stays the
    unnumbered one. Changes `packs` and `names` in place."""
    leader = str(din or "").split("--")[-1]
    unread = {serial: unit for serial, unit in followers.items() if serial not in packs}
    if leader not in packs and leader not in names:
        unread = {}
    name_packs({**unread, **packs}, names, din, count)
    seen = {key.split("--")[-1] for key in (vitals or {}) if key.startswith("TEPINV--")}
    return {serial: {**unit, "name": names[serial],
                     "read": (serial in packs or serial in seen) if seen else None}
            for serial, unit in followers.items() if serial in names}


def _pw2_heatsink_temp(vitals: dict[str, Any], part: str, serial: str) -> float | None:
    """Read a PW2 inverter heatsink by its matching pack part and serial."""
    block = vitals.get(f"TEPINV--{part}--{serial}")
    if not isinstance(block, dict):
        return None
    value = block.get("PINV_HeatsinkTemp")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _pw2_cell_temp(value: Any) -> float | None:
    """Keep valid cell temperatures, including zero and subzero readings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _pw2_electrical(vitals: dict[str, Any], part: str, serial: str) -> dict[str, Any]:
    """Read individual PW2 electrical measurements without another request."""
    if not part.startswith("3012170-"):
        return {}
    inverter = vitals.get(f"TEPINV--{part}--{serial}")
    pod = vitals.get(f"TEPOD--{part}--{serial}")
    inverter = inverter if isinstance(inverter, dict) else {}
    pod = pod if isinstance(pod, dict) else {}

    def number(block: dict[str, Any], key: str) -> float | None:
        value = block.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return None
        return float(value)

    power = number(inverter, "PINV_Pout")
    watts = power * 1000 if power is not None else None
    limiter = inverter.get("PINV_PowerLimiter")
    return {
        "inverter_power": watts,
        "inverter_charge_power": max(-watts, 0) if watts is not None else None,
        "inverter_discharge_power": max(watts, 0) if watts is not None else None,
        "inverter_voltage_l1": number(inverter, "PINV_VSplit1"),
        "inverter_voltage_l2": number(inverter, "PINV_VSplit2"),
        "inverter_voltage": number(inverter, "PINV_Vout"),
        "inverter_frequency": number(inverter, "PINV_Fout"),
        "inverter_nominal_power": number(inverter, "PINV_Pnom"),
        "available_charge_power": number(pod, "POD_available_charge_power"),
        "available_discharge_power": number(pod, "POD_available_dischg_power"),
        "power_limiter": limiter if isinstance(limiter, str) and limiter else None,
    }


def _extract_packs(vitals: dict[str, Any], inventory: BatteryInventory | None = None) -> dict[str, dict[str, Any]]:
    """Per-pack capacity, charge and temperatures from TEPOD vitals blocks,
    with the pack's role from the inventory and, for an expansion pack, the
    serial of its Powerwall (None for a pack the config doesn't list)."""

    def kwh(v: Any) -> float | None:
        return round(v / 1000, 2) if isinstance(v, (int, float)) and v > 0 else None

    def temp(v: Any) -> float | None:
        return round(float(v), 1) if isinstance(v, (int, float)) else None

    def count(v: Any) -> int | None:
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    packs: dict[str, dict[str, Any]] = {}
    for device_key, d in (vitals or {}).items():
        if not device_key.startswith("TEPOD--") or not isinstance(d, dict):
            continue
        parts = device_key.split("--")
        part, serial = (parts[1], parts[2]) if len(parts) >= 3 else ("", device_key)
        unit = inventory.find(serial) if inventory is not None else None
        packs[serial] = {
            "name": _model_name(part, serial),
            "part_number": part,
            "role": unit.role.value if unit is not None else None,
            "powerwall": split_din(unit.powerwall_din)[1] if unit is not None and not unit.is_powerwall else None,
            "full_kwh": kwh(d.get("POD_nom_full_pack_energy")),
            "remaining_kwh": kwh(d.get("POD_nom_energy_remaining")),
            # Keep the existing temperature sensor's meaning: hottest cell on
            # Powerwall 3, thermal controller on Powerwall 2. The latter's
            # actual cell extremes have their own diagnostic sensors.
            "temp_max": temp(d.get("HVP_PackTempMax"))
            if d.get("HVP_PackTempMax") is not None
            else temp((vitals.get(f"TETHC--{part}--{serial}") or {}).get("THC_AmbientTemp")),
            "inverter_heatsink_temp": _pw2_heatsink_temp(vitals, part, serial),
            "cell_temp_min": _pw2_cell_temp(d.get("POD_MinCellTemp")) if part.startswith("3012170-") else None,
            "cell_temp_max": _pw2_cell_temp(d.get("POD_MaxCellTemp")) if part.startswith("3012170-") else None,
            **_pw2_electrical(vitals, part, serial),
            "temp_min": temp(d.get("HVP_PackTempMin")),
            "shunt_temp": temp(d.get("HVP_ShuntTemperature")),
            # Wear (Powerwall 3): already in kWh.
            "discharged_kwh": round(float(d["BMS_kwhDischargeTotal"]), 1)
            if isinstance(d.get("BMS_kwhDischargeTotal"), (int, float)) else None,
            "bms_cycles": count(d.get("BMS_LOG_numFullBattCycles")),
            "over_discharges": count(d.get("BMS_LOG_overDischargeCounter")),
            "alerts": list(d.get("alerts") or []),
        }
    return packs


def _vitals_alerts(vitals: dict[str, Any]) -> set[str]:
    """Every alert the vitals blocks list (gateway, packs, inverters)."""
    return {alert for block in (vitals or {}).values() if isinstance(block, dict)
            for alert in block.get("alerts") or []}


def _gateway_alerts(vitals: dict[str, Any]) -> set[str]:
    """The alerts of the gateway's own vitals block."""
    return {alert for name, block in (vitals or {}).items()
            if name.startswith("STSTSM--") and isinstance(block, dict)
            for alert in block.get("alerts") or []}


def name_packs(packs: dict[str, dict[str, Any]], names: dict[str, str], din: str | None,
               count: int | None = None) -> dict[str, dict[str, Any]]:
    """Give every pack a name of its own, and keep it.

    Packs are named after their model, so two Powerwall 3s (or two Expansion
    Packs) had the same name: their sensors couldn't be told apart, and
    anything keyed by the name (alert sources, the packs in the attributes)
    kept only one of them. The second of a model is "Powerwall 3 (2)", and
    so on.

    `names` (serial -> name) is remembered, and saved: a pack keeps its name
    while another one is missing from the readings (a follower Powerwall 3
    comes and goes) and across restarts. Among packs seen for the first time
    together, the leader's (the serial in the gateway's DIN) is named first,
    then by serial. Changes `packs` and `names` in place.

    `count` is the number of packs in the gateway's config. When the packs
    known here outnumber it, a pack was replaced or removed: the names of
    packs missing from this reading are given up, so a replacement takes
    the name back instead of becoming "(2)". A pack only missing from the
    readings is still counted in the config, so it keeps its name."""
    if count and len(set(names) | set(packs)) > count:
        for serial in [sn for sn in names if sn not in packs]:
            del names[serial]
    leader = str(din or "").split("--")[-1]
    for serial in sorted(packs, key=lambda sn: (sn != leader, sn)):
        if serial not in names:
            base = str(packs[serial].get("name") or DEFAULT_MODEL)
            taken = set(names.values())
            name, number = base, 1
            while name in taken:
                number += 1
                name = f"{base} ({number})"
            names[serial] = name
        packs[serial]["name"] = names[serial]
    return packs


def _missing_powerwalls(inventory: BatteryInventory | None, vitals: dict[str, Any]) -> list[str] | None:
    """Serial numbers of the Powerwall 3s in the gateway's config whose
    readings are missing from vitals. None with fewer than two Powerwall 3s
    (nothing to miss), when the config can't be read, or when vitals has no
    Powerwall 3 at all (the vitals read failed: that says nothing about the
    followers).

    On the signed (v1r) connection the client can't reach follower Powerwall
    3s through the leader; it reads them over the Wi-Fi fallback only."""
    if inventory is None:
        return None
    powerwalls = [unit for unit in inventory.powerwalls if "Powerwall3" in (unit.model or "")]
    if len(powerwalls) < 2:
        return None
    seen = {key.split("--")[-1] for key in (vitals or {}) if key.startswith("TEPINV--")}
    if not seen:
        return None
    return [unit.serial for unit in powerwalls if unit.serial and unit.serial not in seen]


def _pack_count(inventory: BatteryInventory | None) -> int | None:
    """Battery packs in the gateway's config: every Powerwall and each of its
    expansion packs, also those missing from the readings (a follower
    Powerwall 3 on the signed connection). None when the config can't be read
    or lists none."""
    return len(inventory) or None if inventory is not None else None


def _battery_units(inventory: BatteryInventory | None, packs: dict[str, dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Every unit of the inventory without what identifies the site: role,
    model, part number, and whether its pack is in this reading. For the
    diagnostics. None when the config can't be read."""
    if inventory is None:
        return None
    return [{"role": unit.role.value, "model": unit.model, "part_number": unit.part_number,
             "read": unit.serial in packs} for unit in inventory]


def _with_missing_figures(found: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    """The Tesla app's figures `found` with what another backup's `other`
    adds for the same days: one backup's answer can lack a figure that
    another gives. `backend` then names both."""
    if other["today"]["day"] != found["today"]["day"]:
        return found  # read on either side of midnight
    merged, added = dict(found), False
    for which in ("today", "yesterday"):
        mine, theirs = found.get(which), other.get(which)
        if not theirs:
            continue
        if not mine:
            merged[which], added = theirs, True
        elif mine["day"] == theirs["day"] and (extra := {k: v for k, v in theirs.items() if k not in mine}):
            merged[which], added = {**mine, **extra}, True
    if added:
        merged["backend"] = f"{found['backend']}, {other['backend']}"
    return merged


def _figures_complete(found: dict[str, Any]) -> bool:
    """Every sensor's figure is there, for the day it shows."""
    return all(field in (found.get("yesterday" if key in YESTERDAY_FIGURES else "today") or {})
               for key, field in APP_FIGURES.items())


def _current_backup_event(events: dict[str, Any], now: float) -> dict[str, Any]:
    """{"active", "kind", "start", "end"} for the backup event running at
    now (epoch seconds): the manual one, or a scheduled one such as Storm
    Watch. Not active: the next scheduled one, if any."""
    candidates = []
    manual = events.get("manual_backup")
    if manual:
        candidates.append(("manual", manual.get("start_time"), manual.get("duration_seconds")))
    for event in events.get("backup_events") or []:
        candidates.append((event.get("name") or "scheduled", event.get("start_time"), event.get("duration_seconds")))
    found: dict[str, Any] = {"active": False, "kind": None, "start": None, "end": None}
    for kind, start, duration in sorted(candidates, key=lambda c: c[1] or 0):
        if not isinstance(start, (int, float)) or not isinstance(duration, (int, float)):
            continue
        end = start + duration
        if end <= now:
            continue
        active = start <= now
        if active or found["kind"] is None:
            found = {"active": active, "kind": kind,
                     "start": dt_util.utc_from_timestamp(start), "end": dt_util.utc_from_timestamp(end)}
        if active:
            break
    return found


def _continue_backup_event(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """The gateway can replace a running event with one of the same kind
    that starts later, for example when a weather warning is updated (#40):
    while it carries on, keep the time it first began."""
    if (previous and previous.get("active") and current.get("active")
            and previous.get("kind") == current.get("kind")
            and previous["start"] < current["start"] < previous["end"]):
        return {**current, "start": previous["start"]}
    return current


@dataclass
class TedapiRuntimeData:
    """Stored on the config entry while it is loaded."""

    coordinator: TedapiCoordinator
    dispatch: DispatchSession | None = field(default=None)
    off_grid: OffGridSession | None = field(default=None)
    # The entry data and options this setup runs with: an options change
    # is applied in place when only LIVE_OPTIONS differ from these.
    applied_data: dict[str, Any] = field(default_factory=dict)
    applied_options: dict[str, Any] = field(default_factory=dict)
    # MQTT publishing (mqtt_bridge.MqttBridge), while the option is on.
    mqtt: Any = field(default=None)


type TedapiConfigEntry = ConfigEntry[TedapiRuntimeData]


def _log_late_write_error(task: asyncio.Task[None]) -> None:
    """A write whose caller was cancelled: its error has nowhere else to go."""
    if not task.cancelled() and task.exception() is not None:
        _LOGGER.warning("Grid charging write failed after its caller was stopped: %s", scrub(task.exception()))


class TedapiCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the gateway; the Tesla cloud backs up settings when local fails."""

    config_entry: TedapiConfigEntry

    def __init__(self, hass: HomeAssistant, entry: TedapiConfigEntry) -> None:
        data = entry.data
        self._conn_mode: str = data.get(CONF_CONNECTION_MODE, "wifi")
        # Cloud only: the gateway is never asked. The cloud backup is all
        # there is, for the readings its live status has and for the settings.
        self.cloud_only: bool = self._conn_mode == MODE_CLOUD
        self._gw_pwd: str = data.get(CONF_GW_PWD, "")
        # Backup Gateway 1: the customer login takes the full password.
        self._full_login: bool = bool(data.get(CONF_FULL_PASSWORD_LOGIN))
        # A customer password that differs from the sticker (used as is).
        self._customer_pwd: str = data.get(CONF_CUSTOMER_PASSWORD, "")
        # False: the signed connection never logs in as the customer (#23).
        self.customer_login: bool = self._conn_mode != MODE_V1R or bool(data.get(CONF_CUSTOMER_LOGIN, True))
        self._rsa_key_path: str = data.get(CONF_RSA_KEY_PATH, "")
        self._host: str = data.get(CONF_HOST, DEFAULT_HOST_WIFI)
        self._wifi_host: str = data.get(CONF_WIFI_HOST, "") or ""
        self._owners_email: str = data.get(CONF_OWNERS_EMAIL, "") or ""
        self._owners_authpath: str = data.get(CONF_OWNERS_AUTHPATH, "") or hass.config.config_dir
        self._site_id: int | None = data.get(CONF_SITE_ID)
        options = entry.options
        self.restore_settings: bool = True
        self.cloud_readings: bool = False
        self.problem_after = timedelta(minutes=DEFAULT_PROBLEM_MINUTES)
        self._apply_live_options(options)

        self.backends: list[CloudBackend] = self._make_backends(hass, entry)
        self.cloud_enabled: bool = bool(self.backends)
        # Tesla tariff (optional, cloud only): raw tariff, the backup it came
        # from, and when it was last read (monotonic).
        self.tariff_enabled: bool = self.cloud_enabled and bool(options.get(CONF_TESLA_TARIFF, False))
        # One device per Powerwall (#24): read once, a change reloads.
        self.unit_devices: bool = bool(options.get(CONF_UNIT_DEVICES, False))
        self.tariff: dict[str, Any] | None = None
        self.tariff_backend: str | None = None
        self._tariff_at: float | None = None
        # The last tariff written here until Tesla shows it; the writes Tesla
        # doesn't show yet, with when they were sent (monotonic), checked
        # TARIFF_PENDING_SECONDS after the oldest (a newer write doesn't move
        # that); and the rates last sent, to skip an unchanged write.
        self._tariff_wanted: dict[str, Any] | None = None
        self._tariff_pending: list[tuple[float, dict[str, Any]]] = []
        self._tariff_check_at: float | None = None
        self._tariff_writes = 0  # counts set_tariff writes: only the newest one's read-back decides
        self._tariff_last_sent: dict[Any, float] | None = None
        # Settings can be changed over a signed connection, or through the cloud.
        self.control_enabled: bool = self._conn_mode == MODE_V1R or self.cloud_enabled

        self._pw: Any = None
        # The last live readings read, for _fetch_live_or_hold.
        self._last_live: dict[str, Any] | None = None
        # Last good lifetime counters: a missing, zero or lower reading keeps the
        # previous value so total_increasing statistics never see a fake reset.
        # A much lower reading that persists (ENERGY_RESET_POLLS) is a real
        # reset; a small dip is held (ENERGY_RESET_FRACTION).
        self._energy_last: dict[str, float] = {}
        self._energy_lower: dict[str, int] = {}
        self._energy_dip: dict[str, int] = {}
        self.din: str | None = entry.unique_id
        self.firmware_version: str | None = None
        # The firmware that refused battery commands from this key (#52).
        self.commands_refused: str | None = None
        # When the gateway last gave a grid status of its own (#58): a full
        # or fast read, not one held over a missed fast poll. Not kept across
        # restarts: None until the first one after a start.
        self.grid_status_at: datetime | None = None
        # Battery commands go through Tesla's cloud relay (option) while the
        # firmware refuses them locally; the relay client is built on first
        # use, through the backup named in _relay_backend.
        self.dispatch_via_cloud = False
        self._relay_pw: Any = None
        self._relay_backend: str | None = None
        # The local refusal behind a command that then went through the cloud,
        # for the repair (executor -> event loop).
        self._pending_refusal: HomeAssistantError | None = None
        # Tesla's cloud refused to pass a command on: Remote Service Access
        # is off in the Tesla app (repair).
        self.remote_service_needed = False
        # Remote Service Access as the gateway last reported it, read every
        # REMOTE_SERVICE_SECONDS at most.
        self._remote_service: dict[str, Any] | None = None
        self._remote_service_at: float | None = None
        # When the Remote Service Access window this integration opened for a
        # battery command through Tesla's cloud ends (UTC, ISO); None without
        # one. Only that window is ever closed here, also after a restart
        # (saved); _remote_service_saved is the value in the store.
        self.remote_service_opened: str | None = None
        self._remote_service_saved: str | None = None
        self._remote_service_closing = False
        self._remote_service_close_failed = False
        # A command through Tesla's cloud (which may open the window first)
        # and the close of that window take turns, and the close leaves a
        # window alone that a dispatch sent since is using.
        self._remote_service_lock = threading.Lock()
        self._cloud_dispatch_at: float | None = None
        # When the last battery dispatch command was sent (monotonic): it
        # has run out DISPATCH_CLOUD_CHUNK_SECONDS later at most.
        self._dispatch_sent_at: float | None = None
        # The gateway's last answer to each kind of local command, for the
        # diagnostics download (see _note_command).
        self.command_results: dict[str, dict[str, Any]] = {}
        # When the gateway last gave a battery level (UTC): set only by a
        # local read that returned one, never by data shown again (a command's
        # result, a tariff read). Battery dispatches renew only while it's fresh.
        self.battery_level_at: datetime | None = None
        self.model: str = detect_model(self.din, None)
        # Alert descriptions and summaries in Home Assistant's language.
        self.texts = shared_texts(hass)
        self.alerts = AlertTracker(self.texts)
        # When a calibration started, and when and how the last one ended.
        self.calibration = CalibrationTracker()
        # Alerts raised or cleared by the latest reading (for the event entity).
        self.alert_changes: list[AlertChange] = []
        # The alert list as the gateway last gave it (the Alerts sensor).
        self._alerts_listed: list[str] | None = None
        # Whether the last reading taken listed alerts of the gateway's own,
        # and when one first came without any (see _gateway_alerts_gone).
        self._gateway_alerts_seen = False
        self._gateway_alerts_missed: datetime | None = None
        self._issues: set[str] = set()

        # Settings the gateway drops from its config now and then (export rule,
        # grid charging): the last value set or seen, written back when missing.
        # Also Time-Based Control's strategy, once it was chosen here.
        self.wanted: dict[str, Any] = dict.fromkeys((*DROPPABLE_SETTINGS, TOU_STRATEGY))
        # A write of a setting and a write-back of the same setting take turns
        # (both run in worker threads). _write_count goes up when a write
        # starts and again when it ends, so a reading that began before a
        # write can tell: it doesn't write the old value back over the new
        # one, and it shows what was written rather than what it read.
        self._setting_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self._write_count: defaultdict[str, int] = defaultdict(int)
        self._write_count_at_read: dict[str, int] = {}
        self._written: dict[str, tuple[Any, int]] = {}  # local writes: value, count when done
        self._cloud_writes_seen = 0  # goes up with every write: see _forget_cloud_values
        # A charge dispatch turned Grid charging on (option "Turn on grid
        # charging for a charge", 2.9.0): it's turned off again when the
        # dispatch ends, also after a restart. Cleared when anyone else
        # changes the setting.
        self.grid_charging_by_dispatch = False
        # The backup reserve to put back after a dispatch session that ran
        # through the reserve (option, 2.11.0), also after a restart; None
        # when there is nothing to put back.
        self.reserve_by_dispatch: int | None = None
        # The last Grid charging value written from Home Assistant, and when
        # (monotonic): a reading can lag a write by a few seconds.
        self._grid_charging_written: tuple[bool, float] | None = None
        self.restores: dict[str, int] = dict.fromkeys((*DROPPABLE_SETTINGS, TOU_STRATEGY), 0)
        self.last_restored: dict[str, datetime | None] = dict.fromkeys((*DROPPABLE_SETTINGS, TOU_STRATEGY))
        self._restore_at: dict[str, float] = {}
        # How long to wait before the next restore of each setting: the
        # minimum, doubled after each failed restore (2.11.0).
        self._restore_wait: dict[str, float] = {}
        # Cloud writes waiting to show up in the readings, by setting.
        self.cloud_writes: dict[str, CloudWrite] = {}
        self.outages = OutageTracker()
        self.daily = DailyEnergy()
        self.battery_net = NetBatteryEnergy()
        self._din_issues_cleared = False
        self.grid_check = GridCheck()
        self.flows = EnergyFlows(self._scan_interval(entry).total_seconds())
        self.capacity_trend = CapacityTrend()
        self.capacity_drops = CapacityDrops()
        self._drop_issues: set[str] = set()
        # Fast polling: the last full read (as fetched) and when (monotonic).
        # Between full reads only power, battery level and grid status are
        # read and laid over it.
        self._full: dict[str, Any] | None = None
        self._full_at: float | None = None
        self.firmware = FirmwareTracker()
        # True while an off-grid run started here is on (set up in __init__).
        self.intentional_off_grid: Callable[[], bool] = lambda: False
        self._write_issues: set[str] = set()
        # The Wi-Fi fallback address's last check: when (monotonic), whether
        # it answered (None until checked), and since when it hasn't.
        self._fallback_checked_at: float | None = None
        self._fallback_ok: bool | None = None
        # The fallback address that has answered at least once (kept across
        # restarts): only one that has worked raises a repair when it stops.
        self._fallback_answered: str | None = None
        self._fallback_down_since: float | None = None
        self._fallback_checking = False
        self._follower_missing = 0
        # Battery packs' names by serial (see name_packs); saved.
        self._pack_names: dict[str, str] = {}
        # Consecutive polls where the gateway refused the password or the key.
        self._password_refused = 0
        self._key_refused = 0
        self._reauth_started = False
        # The gateway at the address is another Powerwall (repair up).
        self._wrong_gateway = False
        # A poll is running: an extra battery level read waits for it
        # instead (set when none is).
        self._polling = False
        self._poll_done = asyncio.Event()
        self._poll_done.set()
        # How long the gateway takes to answer, and how late the event loop
        # runs (Setup health, diagnostics).
        self.read_times = ReadTimes()
        # The last failed signed read was a refused key (password fine): then
        # readings come over the Powerwall's Wi-Fi with its password instead,
        # read-only, through a client of their own (writes never use it).
        self._key_refused_now = False
        self._readonly_pw: LocalPowerwall | None = None
        self._readonly = False
        # How the latest reading came (CONNECTION_PATHS); when the gateway
        # last answered; and the settings it last reported, with when.
        self.connection_path: str | None = None
        self.last_local_read: datetime | None = None
        self.last_known_settings: dict[str, Any] | None = None
        # Gateway down while the cloud backup keeps the settings: logged once.
        self._gateway_down = False
        self._token_expiry: tuple[float, float | None] | None = None
        # Backup events from the gateway: (monotonic time read, raw result).
        self._backup_events: tuple[float, dict[str, Any]] | None = None
        # The backup event last reported (see _continue_backup_event), and the
        # cloud's Storm Watch flag last seen.
        self._backup_event: dict[str, Any] | None = None
        self._storm_active: bool | None = None
        # The last energy totals from the cloud's history (cloud_energy), and
        # the lifetime counters grown by its day totals.
        self._cloud_energy_last: dict[str, Any] | None = None
        self.cloud_counters = CloudEnergy()
        # Cloud only: Tesla's last backup history answer (the grid outages).
        self._cloud_outages: dict[str, Any] | None = None
        # Tesla's last VPP programs answer, and what it said (vpp.vpp_status).
        self._vpp_answer: dict[str, Any] | None = None
        self._vpp: dict[str, Any] | None = None
        # The start or end of a listed VPP event the answer is read again
        # after (with whether an event should run after it), the reads done
        # for it, the timer of the next one, and whether the next poll reads.
        self._vpp_edge: tuple[datetime, bool] | None = None
        self._vpp_edge_reads = 0
        self._vpp_edge_unsub: CALLBACK_TYPE | None = None
        self._vpp_read_due = False
        # The Tesla app's own day figures last read (today's and yesterday's).
        self._app_figures: dict[str, Any] | None = None
        # What the Wall Connectors charged today, as last read.
        self._charging: dict[str, Any] | None = None
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        # Network status, site limits, calibration delay and registered keys
        # (aiopytedapi, async).
        self.extras = GatewayExtras(
            hass, mode=self._conn_mode, host=self._host, gw_pwd=self._gw_pwd, rsa_key_path=self._rsa_key_path,
            full_login=self._full_login, wifi_host=self._wifi_host, din=self.din,
            customer_pwd=self._customer_pwd, customer_login=self.customer_login)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=self._scan_interval(entry),
        )

    @staticmethod
    def _full_seconds(entry: TedapiConfigEntry) -> float:
        """The polling interval: how often everything is read. Through the
        cloud relay at least CLOUD_RELAY_SECONDS: each read is several
        requests through Tesla."""
        seconds = float(entry.options.get(CONF_SCAN_INTERVAL,
                                          entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)))
        return max(seconds, CLOUD_RELAY_SECONDS) if TedapiCoordinator._relay_entry(entry) else seconds

    @staticmethod
    def _relay_entry(entry: TedapiConfigEntry) -> bool:
        return (entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD and bool(entry.data.get(CONF_RSA_KEY_PATH))
                and bool(entry.options.get(CONF_CLOUD_RELAY)))

    @staticmethod
    def _scan_interval(entry: TedapiConfigEntry) -> timedelta:
        """How often the gateway is polled: the fast interval for power when
        one is set and it is shorter than the polling interval, else the
        polling interval. No fast polls through the cloud relay."""
        full = TedapiCoordinator._full_seconds(entry)
        fast = 0 if TedapiCoordinator._relay_entry(entry) else entry.options.get(CONF_POWER_INTERVAL) or 0
        fast = max(MIN_POWER_INTERVAL, float(fast)) if fast and fast > 0 else 0
        return timedelta(seconds=fast if 0 < fast < full else full)

    async def async_request_refresh(self) -> None:
        """A refresh asked for after a setting change, dispatch or grid
        command: a full read, so the new values show straight away (with fast
        polling the next poll would otherwise only read power)."""
        self._full_at = None
        await super().async_request_refresh()

    async def async_refresh(self) -> None:
        self._full_at = None
        await super().async_refresh()

    def _apply_live_options(self, options: Any) -> None:
        self.cloud_readings = bool(options.get(CONF_CLOUD_READINGS, False))
        self.restore_settings = options.get(CONF_RESTORE_EXPORT, True)
        self.problem_after = timedelta(minutes=options.get(CONF_PROBLEM_MINUTES, DEFAULT_PROBLEM_MINUTES))

    @callback
    def async_apply_options(self) -> None:
        """Options that need no reload (LIVE_OPTIONS) changed: use them now.
        The dispatch limits and the diagnostics option are read from the
        options when they're used, and the Alert event entity reads its
        option on every reading."""
        self._apply_live_options(self.config_entry.options)
        if self._suppress_follower_issue():
            self._drop_follower_issue()
        self.update_interval = self._scan_interval(self.config_entry)
        # A longer polling interval needs a longer gap allowance, or the
        # energy flows stop counting.
        self.flows.set_poll_seconds(self.update_interval.total_seconds())
        self.async_update_listeners()

    def _make_backends(self, hass: HomeAssistant, entry: TedapiConfigEntry) -> list[CloudBackend]:
        """The cloud backups in the order chosen in the options. A Fleet API
        backup that was chosen but has no sign-in here (set up before 2.6,
        through the Tesla Fleet integration) is left out until there is one."""
        backends: list[CloudBackend] = []
        data = entry.data
        self.fleet_signin_needed = False
        for name in CLOUD_CHOICES.get(cloud_choice(data, entry.options), ()):
            if name == BACKEND_OWNER and self._owners_email:
                backends.append(CloudBackend(name, self._init_cloud, server=lambda: tesla_cloud.OWNER_API,
                                             extras_seconds=OWNER_EXTRAS_SECONDS, hass=hass))
            elif name == BACKEND_FLEET:
                api = entry_api(hass, entry)
                if api is None:
                    self.fleet_signin_needed = True
                    continue
                fleet = FleetBackup(hass, api, int(data[CONF_FLEET_SITE_ID]))
                provider = data.get(CONF_FLEET_PROVIDER)
                # Every minute through Teslemetry and the user's own Tesla
                # Fleet app alike: Tesla doesn't charge for live_status, and
                # Home Assistant's Tesla Fleet integration reads it as often.
                backends.append(CloudBackend(
                    name, functools.partial(lambda fleet: fleet, fleet),
                    writable=functools.partial(lambda fleet: fleet.can_write, fleet),
                    server=functools.partial(lambda api: api.server, api),
                    extras_seconds=OWNER_EXTRAS_SECONDS, live_seconds=CLOUD_LIVE_SECONDS_FLEET,
                    display=provider_label(provider), hass=hass))
        return backends

    def backend(self, name: str) -> CloudBackend | None:
        return next((b for b in self.backends if b.name == name), None)

    @property
    def connection_mode(self) -> str:
        return self._conn_mode

    @property
    def _log_name(self) -> str:
        """The entry as the log names it: its title, masked (a default title
        holds the DIN); never the gateway's address."""
        return scrub(self.config_entry.title)

    @property
    def follower_host(self) -> str:
        """The address follower Powerwall 3s are read over on the signed
        connection: the Wi-Fi fallback, or the gateway's own address when that
        is the Powerwall's Wi-Fi. Empty when there is none."""
        return self._wifi_host or (self._host if self._host == DEFAULT_HOST_WIFI else "")

    @property
    def local_commands(self) -> bool:
        """The signed connection: every gateway command (dispatch, max
        backup, going off-grid, calibration delay, site limits)."""
        return self._conn_mode == MODE_V1R

    @property
    def dispatch_supported(self) -> bool:
        """Battery dispatch: over the signed connection, or for a cloud-only
        entry through Tesla's cloud relay (relay_dispatch)."""
        return self.local_commands or self.relay_dispatch

    @property
    def dispatch_cloud(self) -> bool:
        """Battery commands the firmware refuses from the key go through
        Tesla's cloud relay instead (option): the signed connection, with a
        cloud backup to carry them; for a cloud-only entry, every one."""
        return ((self.local_commands and bool(self._rsa_key_path) and bool(self.backends)
                 and bool(self.config_entry.options.get(CONF_DISPATCH_CLOUD))) or self.relay_dispatch)

    @property
    def relay_dispatch(self) -> bool:
        """Cloud only, reading the gateway through Tesla's cloud relay, with
        the option for battery commands through Tesla's cloud: every battery
        dispatch and resume goes through the relay with the registered key
        (there is no local connection to try first)."""
        return self.relay and bool(self.config_entry.options.get(CONF_DISPATCH_CLOUD))

    @property
    def max_backup_supported(self) -> bool:
        """Max backup: over the signed connection, or for a cloud-only entry
        through Tesla's cloud relay, with its battery commands
        (relay_dispatch)."""
        return self.local_commands or self.relay_dispatch

    @property
    def relay_off_grid(self) -> bool:
        """Cloud only, reading the gateway through Tesla's cloud relay, with
        the option for going off-grid through Tesla's cloud: the grid
        contactor's commands go through the relay with the registered key."""
        return self.relay and bool(self.config_entry.options.get(CONF_OFF_GRID_CLOUD))

    @property
    def off_grid_supported(self) -> bool:
        """Going off-grid and reconnecting: over the signed connection, or
        for a cloud-only entry through Tesla's cloud relay (relay_off_grid)."""
        return self.local_commands or self.relay_off_grid

    @property
    def commands_via_cloud(self) -> bool:
        """Battery commands go through Tesla's cloud now: longer commands,
        renewed less often."""
        return self.dispatch_via_cloud or self.relay_dispatch

    @property
    def counters_supported(self) -> bool:
        """Whether the gateway's lifetime energy counters can be read: they
        come from its classic API, which needs the customer login. Never
        through the cloud."""
        return self.customer_login and not self.cloud_only

    @property
    def relay(self) -> bool:
        """Cloud only with a registered key and the cloud relay option: the
        gateway itself is read through Tesla's cloud (read-only), so the
        entry has the gateway's own entities."""
        return (self.cloud_only and bool(self._rsa_key_path) and bool(self.backends)
                and bool(self.config_entry.options.get(CONF_CLOUD_RELAY)))

    @property
    def gateway_readings(self) -> bool:
        """Whether the gateway's own readings arrive (locally or through the
        relay): the entities made from them are created."""
        return not self.cloud_only or self.relay

    @property
    def cloud_energy(self) -> bool:
        """Whether the energy counters come from Tesla's cloud history
        instead: no gateway counters (cloud only, or a signed connection
        without the customer login), and a cloud backup to read them from."""
        return bool(self.backends) and not self.counters_supported

    # ------------------------------------------------------------------
    # Clients (executor)
    # ------------------------------------------------------------------

    def _cache_seconds(self) -> int:
        """The client's own cache: shorter than a fast poll, so each one
        reads the gateway."""
        return min(5, max(1, int(self._scan_interval(self.config_entry).total_seconds()) - 1))

    def _init_powerwall(self) -> LocalPowerwall:
        if self.relay:
            # The gateway through Tesla's cloud, with the first cloud backup
            # that works; the key is this entry's, the DIN the entry's own.
            backend = next((b for b in self.backends if not b.failing), None)
            if backend is None:
                raise HomeAssistantError("no cloud backup for the cloud relay")
            api, site_id = backend.get_client().relay_api()
            pw: LocalPowerwall = RelayPowerwall(self.hass, api=api, site_id=site_id,
                                                rsa_key_path=self._rsa_key_path, din=self.din or "",
                                                cache_seconds=self._cache_seconds())
            _LOGGER.debug("Cloud relay client through %s", backend.label)
            return pw
        pw = LocalPowerwall(self.hass, **local_kwargs(
            self._conn_mode, self._host, self._gw_pwd, self._rsa_key_path,
            full_login=self._full_login, wifi_host=self._wifi_host, customer_pwd=self._customer_pwd,
            cache_seconds=self._cache_seconds(), customer_login=self.customer_login, din=self.din or ""))
        _LOGGER.debug("Local client for %s [%s, tedapi_mode=%s]", self._host, self._conn_mode, pw.tedapi_mode)
        return pw

    def _init_readonly(self) -> LocalPowerwall:
        """A Wi-Fi password client for the Powerwall's own Wi-Fi: readings
        while the gateway refuses the key. It can't change settings."""
        return LocalPowerwall(self.hass, **local_kwargs(
            MODE_WIFI, self.follower_host, self._gw_pwd, "", cache_seconds=self._cache_seconds()))

    def _init_cloud(self) -> OwnerBackup:
        return OwnerBackup(self.hass, self._owners_authpath, self._owners_email, self._site_id or None).connect()

    # ------------------------------------------------------------------
    # Reads (executor)
    # ------------------------------------------------------------------

    def _full_due(self) -> bool:
        """Whether this poll is a full read (else only the live readings, laid
        over the last full read: fast polling)."""
        full, read_at = self._full, self._full_at
        full_seconds = self._full_seconds(self.config_entry)
        return not (full is not None and read_at is not None and self.update_interval is not None
                    and self.update_interval.total_seconds() < full_seconds
                    # A second early: timers drift, and a full read a poll
                    # late would stretch the polling interval.
                    and time.monotonic() - read_at < full_seconds - 1)

    def _fetch_all(self) -> dict[str, Any]:
        """A full read, or between two of them (fast polling) only the live
        readings laid over the last full read."""
        if not self._full_due():
            before = (self._last_live or {}).get("grid_status")
            live = self._fetch_live_or_hold(self._pw)
            fast = {**(self._full or {}), **live, "full_read": False}
            if live.get("held") or live["grid_status"] in (None, before):
                return fast
            # The grid went or came back: a full read now, for the alerts that
            # tell an outage from an off-grid run asked for elsewhere. Should
            # it fail, the fast read stands.
            try:
                return self._fetch_all_full()
            except (KeyNotAuthorizedError, GatewayAuthError):
                raise
            except (TedapiError, TimeoutError) as err:
                _LOGGER.debug("The full read after a grid status change failed: %s", scrub(err))
                return fast
        return self._fetch_all_full()

    def _fetch_all_full(self) -> dict[str, Any]:
        # Through the relay nothing is written back (it refuses commands).
        data = {**self._fetch_full(readonly=self.relay), "relay": self.relay}
        self._full, self._full_at = dict(data), time.monotonic()
        self._last_live = {key: data.get(key) for key in LIVE_KEYS}
        return data

    def _fetch_live_or_hold(self, pw: Any) -> dict[str, Any]:
        """The live readings, or the last ones ("held") for a single fast
        poll the gateway doesn't answer or answers without readings, as it
        does for a moment after a settings change now and then. The next
        miss fails the poll. A refused key or password is never held."""
        try:
            live = self._fetch_live(pw)
            if live["battery_soe"] is None and live["grid_status"] is None:
                raise TedapiError("the gateway's answer had no readings")
        except (KeyNotAuthorizedError, GatewayAuthError):
            raise
        except (TedapiError, TimeoutError) as err:
            if self._last_live is None or self._last_live.get("held"):
                raise
            _LOGGER.debug("The gateway didn't answer a fast read (%s): keeping the last readings for one poll",
                          scrub(err))
            self._last_live = {**self._last_live, "held": True}
            return {**self._last_live, "lan_failed": _lan_failed(pw)}
        self._last_live = live
        return {**live, "held": False}

    def _fetch_live(self, pw: Any) -> dict[str, Any]:
        """Power, battery level and grid status only (fast polling)."""
        pw.power()  # fails when the gateway can't be reached, see _fetch_full
        aggregates = self._read_aggregates(pw)
        soe = pw.level()
        soe_value = round(soe, 1) if isinstance(soe, (int, float)) else None
        return {
            "solar_power": _instant_power(aggregates, "solar"),
            "battery_power": _instant_power(aggregates, "battery"),
            "grid_power": _instant_power(aggregates, "site"),
            "home_power": _home_power(aggregates),
            "battery_soe": soe_value,
            "battery_level": app_soc(soe_value),
            "grid_status": pw.grid_status(),
            "lan_failed": _lan_failed(pw),
        }

    def _fetch_readonly(self) -> dict[str, Any] | None:
        """The gateway refuses the key: a full read over the Powerwall's own
        Wi-Fi with its password, read-only (dropped settings aren't written
        back). None when that fails too."""
        try:
            if self._readonly_pw is None:
                self._readonly_pw = self._init_readonly()
            return {**self._fetch_full(self._readonly_pw, readonly=True), "readonly": True}
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Read-only Wi-Fi read failed: %s", scrub(err))
            self._readonly_pw = None
            return None

    def _fetch_full(self, pw: Any = None, *, readonly: bool = False) -> dict[str, Any]:
        pw = self._pw if pw is None else pw
        # power() fails when the gateway can't be reached (the local read then
        # fails as before); its values aren't used, see _instant_power.
        pw.power()
        aggregates = self._read_aggregates(pw)
        soe = pw.level()
        grid_status = pw.grid_status()
        health = self._read_site_health(pw)

        vitals: dict[str, Any] = {}
        try:
            vitals = pw.vitals() or {}
        except Exception:  # noqa: BLE001
            pass

        version: str | None = None
        try:
            version = pw.version()
        except Exception:  # noqa: BLE001
            pass

        din: str | None = None
        try:
            din = pw.din()
        except Exception:  # noqa: BLE001
            pass
        if not din:
            # A gateway that answers without its DIN isn't answering properly:
            # raise so a fresh client (new login) is built on the next poll.
            raise RuntimeError("no DIN from the gateway, reconnecting")
        if not self._same_gateway(din):
            # Before any setting is read or written back.
            raise WrongGateway("the gateway at this address is a different Powerwall")

        self._write_count_at_read = dict(self._write_count)
        control = self._read_control(pw) if self.control_enabled else {}
        config = self._read_config(pw) if self.control_enabled else None
        for key in CONTROL_KEYS:
            written = self._written.get(key)
            if key in control and written is not None and written[1] > self._write_count_at_read.get(key, 0):
                control[key] = written[0]  # written after this reading began
        site_info = config["site_info"] if config is not None else None
        missing = self._check_dropped(pw, control, site_info) if site_info is not None and not readonly else {}
        soe_value = round(soe, 1) if isinstance(soe, (int, float)) else None
        # The inverter's reading; without one, the gateway's on its grid side.
        grid_frequency = _extract_pinv_value(vitals, "PINV_Fout", "PINV_Fnet", din=din)
        if grid_frequency is None:
            grid_frequency = phases_mod.frequency(vitals, "grid")

        return {
            "solar_power": _instant_power(aggregates, "solar"),
            "battery_power": _instant_power(aggregates, "battery"),
            "grid_power": _instant_power(aggregates, "site"),
            "home_power": _home_power(aggregates),
            "battery_soe": soe_value,
            "battery_level": app_soc(soe_value),
            "grid_status": grid_status,
            "grid_frequency": grid_frequency,
            "home_frequency": phases_mod.frequency(vitals, "home"),
            "grid_voltage": _extract_pinv_value(vitals, "PINV_Vout", "PINV_VSplit1", din=din),
            "din": din,
            "firmware_version": version,
            "strings": _extract_strings(vitals, din),
            "fans": _extract_fans(vitals, din),
            "unit_serials": unit_serials(vitals, din),
            "phases": phases_mod.extract(vitals),
            "full_read": True,
            "held": False,
            "tedapi_mode": getattr(pw, "tedapi_mode", None),
            "lan_failed": _lan_failed(pw),
            "backup_event": self._read_backup_event(pw),
            "remote_service": self._read_remote_service(pw),
            "site_health": health,
            **self._fetch_extras(pw, vitals, aggregates, grid_status),
            "local_ok": True,
            **{key: control.get(key) for key in CONTROL_KEYS},
            "control_source": control.get("source"),
            "control_backend": control.get("backend"),
            **{f"{key}_missing": missing.get(key, False) for key in DROPPABLE_SETTINGS},
            # Experimental: a site_info flag the gateway keeps only while it is on.
            "solar_curtailment": bool(site_info.get(SOLAR_CURTAILMENT_KEY)) if site_info is not None else None,
            # Import and export limits, from the same config read.
            "site_limits": SiteLimits.from_site_info(site_info).to_dict() if site_info is not None else None,
            **self._check_tou_strategy(pw, config, readonly),
        }

    @staticmethod
    def _read_control_from(pw: Any) -> dict[str, Any]:
        readers = {
            "operation_mode": pw.get_mode,
            "reserve": pw.get_reserve,
            "grid_charging": pw.get_grid_charging,
            "grid_export": pw.get_grid_export,
        }
        values: dict[str, Any] = {}
        for key, read in readers.items():
            try:
                values[key] = read()
            except Exception:  # noqa: BLE001
                values[key] = None
        return values

    def _read_control(self, local: Any) -> dict[str, Any]:
        """Settings from the gateway; any field it can't give comes from the
        cloud. "source" says which answered (local/cloud/mixed)."""
        values = self._read_control_from(local) if local is not None else dict.fromkeys(CONTROL_KEYS)
        missing = [key for key in CONTROL_KEYS if values.get(key) is None]
        source = "local"
        backend = None
        if missing and self.cloud_enabled:
            cloud_values = self._cloud_settings()
            for key in missing:
                values[key] = cloud_values.get(key)
            got = [key for key in missing if values[key] is not None]
            if got:
                source = "cloud" if len(got) == len(CONTROL_KEYS) else "mixed"
                backend = cloud_values.get("backend")
        values["source"] = source if any(values.get(k) is not None for k in CONTROL_KEYS) else None
        values["backend"] = backend
        return values

    def _cloud_settings(self) -> dict[str, Any]:
        """Settings from the first cloud backup (in order) that gives them;
        "backend" names it."""
        for backend in self.backends:
            values = self._backend_settings(backend)
            if any(v is not None for v in values.values()):
                return {**values, "backend": backend.name}
        return {}

    def _backend_settings(self, backend: CloudBackend, check: bool = False) -> dict[str, Any]:
        """Settings from one cloud backup, cached for CLOUD_CACHE_SECONDS.
        Once its repair is up, only the hourly check (check=True) tries again."""
        now = time.monotonic()
        if backend.cache and now - backend.cache[0] < CLOUD_CACHE_SECONDS:
            return backend.cache[1]
        if backend.failing and not check:
            return {}
        seen = self._cloud_writes_seen
        try:
            values = self._read_control_from(backend.get_client())
        except Exception as err:  # noqa: BLE001
            # Login failed (counted in get_client). Cached like a good read:
            # retrying every poll would hammer the Tesla API.
            _LOGGER.debug("%s settings read failed: %s", backend.label, err)
            backend.drop()
            backend.cache = (now, {})
            return {}
        if any(v is not None for v in values.values()):
            if self._cloud_writes_seen == seen:  # else a write came meanwhile: read again next time
                backend.cache = (now, values)
            backend.note_ok(dt_util.utcnow())
        else:
            # Logged in but every read failed, e.g. a refreshed token the
            # Owner API rejects (or the internet went down): log in again
            # next time.
            _LOGGER.debug("%s settings read returned nothing", backend.label)
            backend.note_failure()
            backend.drop()
            backend.cache = (now, {})
        return values

    def _check_cloud(self, backends: list[CloudBackend]) -> None:
        """A fresh read of each backup (not the cache): proves it still works
        and renews the Owner API token while it is idle."""
        for backend in backends:
            backend.cache = None
            self._backend_settings(backend, check=True)
            if backend.name == BACKEND_OWNER:
                self._token_expiry = None  # re-read: the refresh rewrites the file

    def read_gateway_config(self) -> dict[str, Any]:
        """The gateway's whole configuration, for diagnostics (blocking)."""
        pw = self._pw
        if pw is None:
            raise HomeAssistantError("not connected to the gateway")
        return pw.get_config() or {}

    def read_vpp_programs(self) -> dict[str, Any]:
        """Tesla's VPP programs for the site through each cloud backup, for
        diagnostics (blocking; one request each, only when diagnostics are
        downloaded): what an enrolled site's answer looks like (#62)."""
        answers: dict[str, Any] = {}
        for backend in self.backends:
            try:
                answers[backend.name] = backend.get_client().get_programs()
            except Exception as err:  # noqa: BLE001
                answers[backend.name] = {"error": f"{type(err).__name__}: {scrub(err)}"}
        return answers

    @staticmethod
    def _read_config(pw: Any) -> dict[str, Any] | None:
        """The gateway's own config (with its "site_info"), or None if it
        can't be read. No config at all (the gateway is stalled) is "can't be
        read", not "every setting dropped"."""
        try:
            config = pw.get_config()
        except Exception:  # noqa: BLE001
            return None
        return config if isinstance(config, dict) and isinstance(config.get("site_info"), dict) else None

    def _check_dropped(self, pw: Any, control: dict[str, Any], site_info: dict[str, Any]) -> dict[str, bool]:
        """Which settings in DROPPABLE_SETTINGS are missing from the gateway's
        own config, after writing them back where possible."""
        return {key: self._check_setting(pw, control, key, site_info) for key in DROPPABLE_SETTINGS}

    def _check_setting(self, pw: Any, control: dict[str, Any], key: str, site_info: dict[str, Any]) -> bool:
        """True while a setting that was set is missing from the gateway's config.

        A missing field normally means Tesla's default, which the client
        reports ("battery_ok" export, grid charging allowed). But the Powerwall
        also drops a field that was set, now and then, while the Tesla cloud
        keeps it. Then the entity shows the value that was set and, over a
        signed connection, it is written back."""
        field, default = DROPPABLE_SETTINGS[key]
        if site_info.get(field) is not None:
            if control.get(key) is not None and not self._written_since_read(key):
                self.wanted[key] = control[key]
            return False
        if self.wanted[key] is None and self.cloud_enabled:
            # Never seen locally since setup: the cloud keeps the value.
            self.wanted[key] = self._cloud_settings().get(key)
        wanted = self.wanted[key]
        if wanted is None or wanted == default:
            return False  # nothing set, or the same as the default
        control[key] = wanted
        setter = pw.set_grid_export if key == "grid_export" else pw.set_grid_charging
        restored = self._restore(key, key.replace("_", " "), wanted, lambda: setter(wanted))
        if self._written_since_read(key) and self.wanted[key] is not None:
            control[key] = self.wanted[key]  # set from here meanwhile: that one shows
        return not restored

    def _written_since_read(self, key: str) -> bool:
        """Whether a write of this setting started or ended since the reading
        in hand began: what that reading says about it is out of date."""
        return self._write_count[key] != self._write_count_at_read.get(key, 0)

    def _restore(self, key: str, name: str, wanted: Any, write: Callable[[], Any]) -> bool:
        """Write a setting the gateway dropped back (the restore option, a
        signed connection), at most once per wait. True when it was written."""
        with self._setting_locks[key]:
            if self._written_since_read(key):
                # Set from here since the config was read: writing the earlier
                # value back would undo that. The next reading decides.
                return False
            return self._restore_now(key, name, wanted, write)

    def _restore_now(self, key: str, name: str, wanted: Any, write: Callable[[], Any]) -> bool:
        last = self._restore_at.get(key)
        wait = self._restore_wait.get(key, RESTORE_MIN_SECONDS)
        if not (self.restore_settings and self._conn_mode == MODE_V1R
                and (last is None or time.monotonic() - last >= wait)):
            return False
        self._restore_at[key] = time.monotonic()
        try:
            ok = self._write_ok(write())
        except Exception as err:  # noqa: BLE001
            ok = False
            _LOGGER.debug("Restoring %s failed: %s", name, err)
        if ok:
            self.restores[key] += 1
            self.last_restored[key] = dt_util.utcnow()
            self._restore_wait[key] = RESTORE_MIN_SECONDS
            # Normal: the gateway drops these about hourly. Only a failed
            # restore is worth a warning.
            _LOGGER.info("The Powerwall dropped its %s setting; restored it to %s", name, wanted)
            return True
        # A gateway that refuses the write (firmware that no longer takes
        # it from this key, say) isn't asked again every two minutes: the
        # wait doubles each time, up to an hour. The warning once per
        # streak; the retries at info level.
        self._restore_wait[key] = min(wait * 2, RESTORE_MAX_SECONDS)
        log = _LOGGER.warning if wait == RESTORE_MIN_SECONDS else _LOGGER.info
        log("The Powerwall dropped its %s setting; restoring %s failed, next try in %d minutes",
            name, wanted, self._restore_wait[key] // 60)
        return False

    def _check_tou_strategy(self, pw: Any, config: dict[str, Any] | None, readonly: bool) -> dict[str, Any]:
        """Time-Based Control's strategy in the gateway's config (signed
        connection). One that was chosen here and is gone from the config is
        shown as chosen and written back, like the settings the gateway drops
        (_check_setting); one never chosen here is left alone."""
        strategy = config.get("strategy") if config is not None and self.local_commands else None
        value = strategy.get("TOU_mode") if isinstance(strategy, dict) else None
        if isinstance(value, str) and value:
            if self.wanted[TOU_STRATEGY] is not None and not self._written_since_read(TOU_STRATEGY):
                self.wanted[TOU_STRATEGY] = value  # changed elsewhere since: that one counts now
            return {TOU_STRATEGY: value, f"{TOU_STRATEGY}_missing": False}
        wanted = self.wanted[TOU_STRATEGY]
        if wanted is None or config is None or not self.local_commands:
            return {TOU_STRATEGY: None, f"{TOU_STRATEGY}_missing": False}
        restored = not readonly and self._restore(TOU_STRATEGY, "Time-Based Control strategy", wanted,
                                                  lambda: self._write_tou_strategy(pw, wanted))
        if self._written_since_read(TOU_STRATEGY) and self.wanted[TOU_STRATEGY] is not None:
            wanted = self.wanted[TOU_STRATEGY]  # chosen here meanwhile
        return {TOU_STRATEGY: wanted, f"{TOU_STRATEGY}_missing": not restored}

    @staticmethod
    def _write_tou_strategy(pw: Any, strategy: str) -> bool:
        """Write the strategy to the gateway's config. The gateway stores any
        text it is given, so the library reads the config back: False when
        the value read back isn't the one written."""
        return pw.set_tou_strategy(strategy).confirmed is not False

    def _take_energy(self, key: str, value: Any) -> None:
        """Keep a lifetime counter reading (Wh) if it's plausible: positive and
        not lower than the last one. A reading below ENERGY_RESET_FRACTION of
        the last one only counts once it has stayed that low for
        ENERGY_RESET_POLLS readings in a row: the counter was reset, and Home
        Assistant's statistics start a new cycle from it. A smaller dip never
        counts: the last value is kept until the counter passes it again, as a
        reset taken there would add the whole counter to today's energy."""
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            return
        kwh = round(value / 1000, 3)
        last = self._energy_last.get(key)
        if last is None or kwh >= last:
            self._energy_last[key] = kwh
            self._energy_lower.pop(key, None)
            self._energy_dip.pop(key, None)
            return
        if kwh >= last * ENERGY_RESET_FRACTION:
            self._energy_lower.pop(key, None)
            dip = self._energy_dip.get(key, 0) + 1
            self._energy_dip[key] = dip
            if dip == ENERGY_RESET_POLLS:
                _LOGGER.warning("The Powerwall's %s counter reads %s kWh, below its last reading of %s kWh; "
                                "keeping %s kWh until it passes it", key.replace("_", " "), kwh, last, last)
            return
        self._energy_dip.pop(key, None)
        lower = self._energy_lower.get(key, 0) + 1
        if lower < ENERGY_RESET_POLLS:
            self._energy_lower[key] = lower
            return
        _LOGGER.warning("The Powerwall's %s counter went back from %s to %s kWh and stayed there; "
                        "taking it as a counter reset", key.replace("_", " "), last, kwh)
        self._energy_last[key] = kwh
        self._energy_lower.pop(key, None)

    def _read_backup_event(self, pw: Any) -> dict[str, Any] | None:
        """The backup event running now (manual "max backup" or one the Tesla
        cloud scheduled, such as Storm Watch), from the gateway over signed
        v1r. None when it can't be read."""
        if getattr(pw, "tedapi_mode", None) != "v1r":
            return None
        now = time.monotonic()
        if self._backup_events is None or now - self._backup_events[0] >= BACKUP_EVENTS_SECONDS:
            try:
                events = pw.get_backup_events()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Reading backup events failed: %s", err)
                events = None
            if events is None:
                if self._backup_events is None:
                    return None
            else:
                self._backup_events = (now, events)
        event = _continue_backup_event(self._backup_event, _current_backup_event(self._backup_events[1], time.time()))
        self._backup_event = event
        return event

    def _fetch_cloud_only(self) -> dict[str, Any]:
        """Gateway unreachable, or cloud only: the settings from the cloud.
        Sensors read local_ok and show unavailable, unless the cloud's live
        status stands in for them."""
        control = self._read_control(None)
        return {
            "local_ok": False,
            "din": self.din,
            "firmware_version": self.firmware_version,
            **{key: control.get(key) for key in CONTROL_KEYS},
            "control_source": control.get("source"),
            "control_backend": control.get("backend"),
        }

    @staticmethod
    def _read_aggregates(pw: Any) -> dict[str, Any]:
        """The gateway's meters (power and lifetime energy per section), or
        {} when they can't be read."""
        try:
            aggregates = pw.poll("/api/meters/aggregates")
        except Exception:  # noqa: BLE001
            return {}
        return aggregates if isinstance(aggregates, dict) else {}

    def _fetch_extras(self, pw: Any, vitals: dict[str, Any], aggregates: dict[str, Any],
                      grid_status: str | None) -> dict[str, Any]:
        """Lifetime energy, capacity, temperatures, alerts and backup time.
        Each read is independent so one failing never blocks the rest."""
        # Without the customer login the gateway never gives the counters:
        # they stay empty, also for an entry that read them before.
        energy: dict[str, float | None] = dict.fromkeys(ENERGY_COUNTERS)
        if self.counters_supported:
            for key, (section, fld) in ENERGY_COUNTERS.items():
                value = (aggregates.get(section) or {}).get(fld)
                self._take_energy(key, value)
                energy[key] = self._energy_last.get(key)

        full_wh = remaining_wh = None
        try:
            status = pw.system_status() or {}
            full_wh = status.get("nominal_full_pack_energy")
            remaining_wh = status.get("nominal_energy_remaining")
        except Exception:  # noqa: BLE001
            pass

        gateway_started = None
        try:
            started = (pw.status() or {}).get("start_time")
            if started:
                gateway_started = datetime.strptime(started, "%Y-%m-%d %H:%M:%S %z")
        except Exception:  # noqa: BLE001
            pass

        # The client lists the alerts in vitals plus one for the grid status.
        # On 12-02 a gateway timing out gave an empty list, then only
        # SystemConnectedToGrid, for 7 minutes, and every alert started
        # again. So no list (no data) unless this reading has vitals and the
        # grid status, and the vitals' own alerts are always in it. A list
        # without a grid alert means the grid status wasn't read for it.
        alerts: list[str] | None = None
        if vitals and grid_status is not None:
            listed: set[str] = set()
            try:
                listed = set(pw.alerts() or [])
            except Exception:  # noqa: BLE001
                pass
            if listed & GRID_ALERTS and not self._gateway_alerts_gone(vitals):
                alerts = sorted(listed | _vitals_alerts(vitals))

        backup_hours = None
        try:
            backup_hours = pw.get_time_remaining()
        except Exception:  # noqa: BLE001
            pass

        def num(v: Any, minimum: float = 0) -> TypeGuard[float]:
            return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= minimum

        # The energy above the app's 0 %: the bottom APP_HIDDEN_PCT can't be
        # used, even in an outage. The client's backup time divides all of
        # the remaining energy by the load, so it's scaled to this part.
        usable_wh = None
        if num(full_wh) and full_wh > 0 and num(remaining_wh):
            usable_wh = max(0.0, remaining_wh - full_wh * APP_HIDDEN_PCT / 100)
        if num(backup_hours) and usable_wh is not None and num(remaining_wh) and remaining_wh > 0:
            backup_hours = backup_hours * usable_wh / remaining_wh
        else:
            backup_hours = None

        config = None
        try:
            config = pw.get_config()
        except Exception:  # noqa: BLE001
            pass

        inventory = battery_inventory(config, self.din)
        packs = _extract_packs(vitals, inventory)
        followers = name_units(packs, _follower_stubs(inventory), vitals, self._pack_names, din=self.din,
                               count=_pack_count(inventory))

        return {
            "energy": energy,
            "follower_units": followers,
            "missing_powerwalls": _missing_powerwalls(inventory, vitals),
            "pack_count": _pack_count(inventory),
            "battery_units": _battery_units(inventory, packs),
            "site_details": site_details(config),
            "battery_full_kwh": round(full_wh / 1000, 2) if num(full_wh) and full_wh > 0 else None,
            "battery_remaining_kwh": round(remaining_wh / 1000, 2) if num(remaining_wh) else None,
            "battery_usable_kwh": round(usable_wh / 1000, 2) if usable_wh is not None else None,
            "packs": packs,
            "inverter_ambient_temp": _extract_pinv_value(vitals, "PCH_AmbientTemp", din=self.din),
            "inverter_heatsink_temp": _extract_pinv_value(vitals, "PCH_heatsinkTemp", din=self.din),
            "inverter_temps": _extract_follower_inverter_temps(vitals, self.din),
            "alerts": alerts,
            "backup_hours": round(backup_hours, 2) if num(backup_hours) else None,
            "gateway_started": gateway_started,
        }

    def _gateway_alerts_gone(self, vitals: dict[str, Any]) -> bool:
        """A reading where the gateway lists none of its own alerts, right
        after one where it listed some: no alert data, until a second one
        HELD_FOR later says the same (sooner, it can be the client's cached
        copy). On 12-05 a reading 5 s after a settings write came with part of
        the gateway's data missing, its alerts among it: both cleared and
        started again 13 s later."""
        now = dt_util.utcnow()
        listed = bool(_gateway_alerts(vitals))
        if listed or not self._gateway_alerts_seen:
            self._gateway_alerts_seen = listed
            self._gateway_alerts_missed = None
            return False
        if self._gateway_alerts_missed is None:
            self._gateway_alerts_missed = now
        if now - self._gateway_alerts_missed < HELD_FOR:
            return True
        self._gateway_alerts_seen = False
        self._gateway_alerts_missed = None
        return False

    # ------------------------------------------------------------------
    # Writes (executor)
    # ------------------------------------------------------------------

    @staticmethod
    def _write_ok(result: Any) -> bool:
        """A write that was accepted. A local write that fails raises; a
        cloud backup may answer None, False or {"error": ...} instead."""
        return bool(result) and not (isinstance(result, dict) and "error" in result)

    def _write(self, what: str, write: Any, kind: str | None) -> str | None:
        """Run write(pw) on the gateway (signed connection only), then on each
        cloud backup in order until one accepts it. Returns the backup's name
        when the cloud took it. kind names the setting in the command results;
        None for the cloud's own settings, which the gateway is never asked."""
        self._forget_cloud_values()
        try:
            return self._write_now(what, write, kind)
        finally:
            # Again: a cloud read that began during the write may hold the
            # values from before it.
            self._forget_cloud_values()

    def _forget_cloud_values(self) -> None:
        """Drop what the cloud backups last said, and keep a cloud read on
        its way from storing its answer (_cloud_writes says a write came)."""
        self._cloud_writes_seen += 1
        for backend in self.backends:
            backend.cache = backend.extras = None

    def _write_now(self, what: str, write: Any, kind: str | None) -> str | None:
        local = kind is not None
        if not (self.control_enabled if local else self.cloud_enabled):
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="settings_need_control")
        # The Wi-Fi password session cannot change settings; the gateway accepts
        # the call and ignores it, so it is not tried.
        if kind is not None and self._conn_mode == MODE_V1R:
            # One reference for the whole call: a poll that fails meanwhile
            # clears self._pw on the event loop.
            pw = self._pw
            if pw is not None:
                try:
                    if self._write_ok(write(pw)):
                        _LOGGER.info("%s (local)", what)
                        self._note_command(kind)
                        return None
                    _LOGGER.warning("%s: local write failed", what)
                    self._note_command(kind, ok=False)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("%s: local write error (%s)", what, scrub(err))
                    self._note_command(kind, err)
            else:
                _LOGGER.warning("%s: gateway not connected", what)
        if not self.cloud_enabled:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_refused_no_cloud")
        errors: list[str] = []
        for backend in self.backends:
            try:
                ok = self._write_ok(write(backend.get_client()))
            except FleetTimeout as err:
                # It may still have been applied: don't send it elsewhere too.
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_cloud_timeout",
                                         translation_placeholders={"backend": backend.label}) from err
            except Exception as err:  # noqa: BLE001
                backend.drop()
                errors.append(f"{backend.label}: {err}")
                continue
            if ok:
                backend.note_ok(dt_util.utcnow())
                # Accepted is not applied: Tesla may change the value (e.g. it
                # caps the reserve). It is read back before it counts as done.
                _LOGGER.info("%s: sent through %s, checking that the Powerwall applies it", what, backend.label)
                return backend.label
            errors.append(f"{backend.label} did not accept it")
        _LOGGER.warning("%s: local and cloud writes failed (%s)", what, scrub("; ".join(errors)))
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_failed")

    def _write_setting(self, key: str, what: str, value: Any, write: Any) -> None:
        self._write_count[key] += 1
        try:
            with self._setting_locks[key]:
                self._written.pop(key, None)
                self.cloud_writes.pop(key, None)
                backend = self._write(what, write, key)
                if backend is not None:
                    now = time.monotonic()
                    self.cloud_writes[key] = CloudWrite(what, value, backend, now + CLOUD_VERIFY_SECONDS,
                                                        now + CLOUD_VERIFY_TIMEOUT_SECONDS)
                if key in DROPPABLE_SETTINGS:
                    self.wanted[key] = value
                if backend is None:
                    self._written[key] = (value, self._write_count[key] + 1)
        finally:
            self._write_count[key] += 1

    def _set_mode(self, mode: str) -> None:
        self._write_setting("operation_mode", f"Operation mode set to {mode}", mode,
                            lambda pw: pw.set_mode(mode))

    def _set_reserve(self, reserve: float) -> None:
        level = int(reserve)
        self._write_setting("reserve", f"Backup reserve set to {level}%", level,
                            lambda pw: pw.set_reserve(level))

    def _set_grid_charging(self, enabled: bool) -> None:
        # A real bool: the local path does bool(mode), so "off" would enable.
        self._write_setting("grid_charging", f"Grid charging set to {'on' if enabled else 'off'}",
                            bool(enabled), lambda pw: pw.set_grid_charging(bool(enabled)))

    def _set_grid_export(self, mode: str) -> None:
        self._write_setting("grid_export", f"Grid export set to {mode}", mode,
                            lambda pw: pw.set_grid_export(mode))

    def _set_solar_curtailment(self, enabled: bool) -> None:
        """Experimental: Tesla's on-grid solar curtailment flag in the gateway's
        config, over the signed connection only (no cloud equivalent). What the
        Powerwall does with it is not documented."""
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="curtailment_needs_v1r")
        try:
            ok = bool(pw.write_config({f"site_info.{SOLAR_CURTAILMENT_KEY}": bool(enabled)}))
            self._note_command("solar_curtailment", ok=ok)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Solar curtailment write error: %s", scrub(err))
            self._note_command("solar_curtailment", err)
            ok = False
        if not ok:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_failed")
        _LOGGER.warning("On-grid solar curtailment (experimental) set to %s (local)", "on" if enabled else "off")

    async def async_set_solar_curtailment(self, enabled: bool) -> None:
        await self.hass.async_add_executor_job(self._set_solar_curtailment, enabled)
        await self.async_request_refresh()

    def _set_tou_strategy(self, strategy: str) -> None:
        """Time-Based Control's strategy, in the gateway's config over the
        signed connection only (the cloud backups have no write for it)."""
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="command_needs_v1r")
        self._write_count[TOU_STRATEGY] += 1
        try:
            with self._setting_locks[TOU_STRATEGY]:
                self._write_tou_strategy_now(pw, strategy)
        finally:
            self._write_count[TOU_STRATEGY] += 1

    def _write_tou_strategy_now(self, pw: Any, strategy: str) -> None:
        try:
            ok = self._write_tou_strategy(pw, strategy)
            self._note_command(TOU_STRATEGY, ok=ok)
            if not ok:
                _LOGGER.warning("Time-Based Control strategy: the Powerwall didn't keep %s", strategy)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Time-Based Control strategy write error: %s", scrub(err))
            self._note_command(TOU_STRATEGY, err)
            ok = False
        if not ok:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_failed")
        self.wanted[TOU_STRATEGY] = strategy
        _LOGGER.info("Time-Based Control strategy set to %s (local)", strategy)

    async def async_set_tou_strategy(self, strategy: str) -> None:
        await self.hass.async_add_executor_job(self._set_tou_strategy, strategy)
        await self.async_request_refresh()

    def _set_storm_watch(self, enabled: bool) -> None:
        # Tesla's Storm Watch service is a cloud setting: no local write.
        self._write(f"Storm Watch set to {'on' if enabled else 'off'}",
                    lambda pw: pw.set_storm_watch(bool(enabled)), None)

    def _set_off_grid_reserve(self, percent: float) -> None:
        self._write(f"Off-grid vehicle charging reserve set to {int(percent)}%",
                    lambda pw: pw.set_off_grid_reserve(int(percent)), None)

    # -- Tesla tariff (optional, cloud only) ------------------------------

    def _tariff_backends(self) -> list[CloudBackend]:
        if not self.cloud_enabled:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="tariff_needs_cloud")
        return [b for b in self.backends if not b.failing]

    def _read_tariff(self) -> tuple[dict[str, Any], str]:
        """The tariff from the first cloud backup (in order) that gives one."""
        errors: list[str] = []
        for backend in self._tariff_backends():
            try:
                tariff = backend.get_client().get_tariff()
            except Exception as err:  # noqa: BLE001
                errors.append(f"{backend.label}: {err}")
                continue
            if isinstance(tariff, dict) and tariff:
                return tariff, backend.label
            errors.append(f"{backend.label}: no tariff")
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="tariff_read_failed",
                                 translation_placeholders={"errors": "; ".join(errors) or "no cloud backup"})

    async def async_read_tariff(self) -> dict[str, Any]:
        tariff, backend = await self.hass.async_add_executor_job(self._read_tariff)
        self.tariff, self.tariff_backend = tariff, backend
        return tariff

    def _write_tariff(self, tou_settings: dict[str, Any]) -> CloudBackend:
        errors: list[str] = []
        for backend in self._tariff_backends():
            try:
                result = backend.get_client().set_tariff(tou_settings)
            except FleetTimeout as err:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="write_cloud_timeout",
                                         translation_placeholders={"backend": backend.label}) from err
            except Exception as err:  # noqa: BLE001
                errors.append(f"{backend.label}: {err}")
                continue
            if self._write_ok(result):
                return backend
            errors.append(f"{backend.label} did not accept it")
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="tariff_write_failed",
                                 translation_placeholders={"errors": "; ".join(errors) or "no cloud backup"})

    async def async_set_tariff(self, tou_settings: dict[str, Any], dry_run: bool, read_back: str = "full",
                               only_if_changed: bool = False) -> dict[str, Any]:
        """Validate, then (unless dry_run) write through the cloud backup and
        read the tariff back from it: for up to 25 s (read_back "full"), once
        after 15 s ("once", for scheduled writes) or not at all ("none").
        "status" is confirmed, pending (Tesla doesn't show it yet: checked
        again later, with a repair if it still doesn't), mismatch (a full
        read-back through the Fleet API shows other rates: a repair) or
        unchanged (only_if_changed, and these rates are the ones last sent or
        Tesla already shows: nothing sent). "warnings" lists what Tesla would
        change."""
        errors = tariff_mod.validate_write(tou_settings)
        if errors:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="tariff_invalid",
                                         translation_placeholders={"errors": "; ".join(errors)})
        warnings = tariff_mod.check_write(tou_settings)
        # Sent with seasons on the sell side: without them the Tesla app
        # shows no sell price (#75).
        tou_settings = tariff_mod.with_sell_seasons(tou_settings)
        wanted = tariff_mod.normalize(tou_settings["tariff_content_v2"]) or {}  # validated: never empty
        unchanged = self._tariff_unchanged(wanted)
        if dry_run:
            backends = self._tariff_backends()
            return {"dry_run": True, "would_send": tou_settings,
                    "backend": backends[0].label if backends else None, "warnings": warnings,
                    "unchanged": unchanged}
        if only_if_changed and unchanged:
            return {"dry_run": False, "backend": None, "confirmed": None, "status": "unchanged",
                    "warnings": warnings}
        backend = await self.hass.async_add_executor_job(self._write_tariff, tou_settings)
        _LOGGER.info("Tesla tariff written through %s", backend.label)
        self._tariff_writes += 1
        write = self._tariff_writes
        self._tariff_wanted = wanted
        self._tariff_last_sent = tariff_mod.as_sent(wanted)
        waits = {"full": TARIFF_READBACK_WAITS, "once": (TARIFF_READBACK_ONCE_SECONDS,)}.get(read_back, ())
        confirmed = await self._read_back_tariff(backend, waits, wanted) if waits else False
        if write != self._tariff_writes:
            # Another tariff was written during the read-back: Tesla showing
            # that one isn't a fault of this one, and its own read-back decides.
            status = "replaced"
            _LOGGER.debug("Tesla tariff written through %s was replaced by a newer write", backend.label)
        elif confirmed:
            status = "confirmed"
            self._tariff_matches()
        elif read_back == "full" and backend.name != BACKEND_OWNER:
            status = "mismatch"  # the Fleet API shows a new tariff at once
            self._tariff_mismatch(backend.label)
        else:
            status = "pending"
            self._tariff_add_pending(wanted)
            _LOGGER.debug("Tesla tariff written through %s; not shown yet, checking again later", backend.label)
        self.async_update_listeners()
        return {"dry_run": False, "backend": backend.label, "confirmed": confirmed, "status": status,
                "warnings": warnings}

    def _tariff_unchanged(self, wanted: dict[str, Any]) -> bool:
        """Whether these are the rates last sent, or the ones Tesla shows."""
        if self._tariff_last_sent is not None and tariff_mod.as_sent(wanted) == self._tariff_last_sent:
            return True
        shown = tariff_mod.normalize(self.tariff)
        return tariff_mod.same_rates(wanted, shown) and not tariff_mod.sell_seasons_missing(wanted, shown)

    def _tariff_add_pending(self, wanted: dict[str, Any]) -> None:
        self._tariff_pending = [*self._tariff_pending, (time.monotonic(), wanted)][-TARIFF_PENDING_MAX:]
        self._tariff_check_at = self._tariff_pending[0][0] + TARIFF_PENDING_SECONDS

    async def _read_back_tariff(self, backend: CloudBackend, waits: tuple[float, ...],
                                wanted: dict[str, Any]) -> bool:
        """Whether the backend written through shows the wanted rates within
        the read-back waits. Given up when a newer write came."""
        write = self._tariff_writes
        for wait in waits:
            await asyncio.sleep(wait)
            if write != self._tariff_writes:
                return False
            try:
                # get_client can log in or renew the token: run it in the
                # executor with the read, not on the event loop.
                actual = await self.hass.async_add_executor_job(lambda: backend.get_client().get_tariff())
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Tesla tariff read-back through %s failed: %s", backend.label, err)
                continue
            if isinstance(actual, dict) and actual:
                self.tariff, self.tariff_backend = actual, backend.label
                if tariff_mod.same_rates(wanted, tariff_mod.normalize(actual)):
                    return True
        return False

    def _tariff_matches(self) -> None:
        self._tariff_wanted, self._tariff_pending, self._tariff_check_at = None, [], None
        issue_id = f"tariff_write_{self.config_entry.entry_id}"
        if issue_id in self._write_issues:
            self._write_issues.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _tariff_mismatch(self, backend: str) -> None:
        _LOGGER.warning("Tesla tariff written through %s, but the rates read back differ", backend)
        self._tariff_pending, self._tariff_check_at = [], None
        self._tariff_last_sent = None  # not applied: only_if_changed sends it again
        issue_id = f"tariff_write_{self.config_entry.entry_id}"
        self._write_issues.add(issue_id)
        ir.async_create_issue(self.hass, DOMAIN, issue_id, is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="tariff_write_mismatch",
                              translation_placeholders={"backend": backend})

    def _check_tariff_write(self) -> None:
        """After a tariff read: confirm the last write; if Tesla shows an
        earlier one of ours, those up to it are done (it's catching up); raise
        the repair only when the oldest write still unconfirmed is overdue."""
        if self._tariff_wanted is None:
            return
        actual = tariff_mod.normalize(self.tariff)
        if tariff_mod.same_rates(self._tariff_wanted, actual):
            self._tariff_matches()
            return
        shown = [i for i, (_, rates) in enumerate(self._tariff_pending) if tariff_mod.same_rates(rates, actual)]
        if shown:
            self._tariff_pending = self._tariff_pending[shown[-1] + 1:]
        if self._tariff_pending and self._tariff_pending[0][0] + TARIFF_PENDING_SECONDS <= time.monotonic():
            self._tariff_mismatch(self.tariff_backend or "the cloud backup")
            return
        self._tariff_check_at = (self._tariff_pending[0][0] + TARIFF_PENDING_SECONDS
                                 if self._tariff_pending else None)

    def _cloud_extras(self) -> dict[str, Any]:
        """Storm Watch and other cloud-only values from the first backup (in
        order) that gives them; "backend" names it."""
        for backend in self.backends:
            if backend.failing:
                continue
            now = time.monotonic()
            if backend.extras is not None and now - backend.extras[0] < backend.extras_seconds:
                values = backend.extras[1]
            else:
                seen = self._cloud_writes_seen
                try:
                    values = backend.get_client().get_extras() or {}
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("%s Storm Watch read failed: %s", backend.label, err)
                    values = {}
                if values:
                    values["updated"] = dt_util.utcnow().isoformat()
                    # As Tesla sent them (#62: an event ran while they said nothing).
                    _LOGGER.debug("%s grid services: enabled %s, active %s", backend.label,
                                  values.get("grid_services_enabled"), values.get("grid_services_active"))
                if self._cloud_writes_seen == seen:  # else a write came meanwhile
                    backend.extras = (now, values)
            if any(v is not None for v in values.values()):
                return {**values, "backend": backend.name}
        return {}

    def _command_error(self, what: str, err: Exception, kind: str) -> None:
        """A local command failed (no answer, a dropped connection, a
        gateway that refuses or doesn't know the command). Logged here; the
        caller reports it like a refusal (None), so everything that sends
        commands sees a HomeAssistantError and nothing else."""
        self._note_command(kind, err)
        if isinstance(err, GatewayRejectedError):
            _LOGGER.warning("%s: the Powerwall refused the command (error %s: %s)", what, err.code, scrub(err.message))
        else:
            _LOGGER.warning("%s: the command failed before the Powerwall answered (%s: %s)",
                            what, type(err).__name__, scrub(err))

    def _note_command(self, kind: str, err: Exception | None = None, ok: bool = True) -> None:
        """Keep the gateway's last answer to each kind of local command, for
        the diagnostics download: one file then shows which commands this
        firmware takes from this key (#52). "refused" is the gateway's own
        error status, "failed" anything else. Kept until a restart."""
        results = self.command_results.setdefault(kind, {"accepted": 0, "not_accepted": 0})
        last: dict[str, Any] = {
            "at": dt_util.utcnow().isoformat(timespec="seconds"),
            "firmware": split_version(self.firmware_version)[0] if self.firmware_version else None,
        }
        if err is None and ok:
            results["accepted"] += 1
            results["last_accepted"] = last
            return
        if isinstance(err, GatewayRejectedError):
            last.update(result="refused", code=err.code, reason=scrub(err.message))
        else:
            last.update(result="failed", reason=f"{type(err).__name__}: {scrub(err)}" if err is not None else None)
        results["not_accepted"] += 1
        results["last_not_accepted"] = last

    def _max_backup(self, minutes: int | None) -> None:
        """Start (minutes) or cancel (None) a manual backup event over signed
        v1r: the Powerwall charges to full and holds it, as in Storm Watch.
        A cloud-only entry sends it through Tesla's cloud relay."""
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r" or not self.max_backup_supported:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="max_backup_needs_v1r")
        kind = "max_backup_cancel" if minutes is None else "max_backup_start"

        def send(target: Any) -> Any:
            return (target.cancel_max_backup() if minutes is None
                    else target.schedule_max_backup(duration_seconds=int(minutes) * 60))

        try:
            if self.cloud_only:
                kind = f"{kind}_cloud"
                ok = self._send_relay(kind, send)
            else:
                ok = send(pw)
            self._note_command(kind, ok=bool(ok))
        except HomeAssistantError:
            raise  # through Tesla's cloud: no cloud backup, or Remote Service Access
        except Exception as err:  # noqa: BLE001
            self._command_error("Max backup", err, kind)
            ok = None
        if not ok:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="backup_event_refused")
        _LOGGER.info("Max backup %s", f"started for {minutes} min" if minutes else "cancelled")
        self._backup_events = None  # read it back on the next poll

    def _send_island(self, off_grid: bool) -> dict[str, Any]:
        """Open (off_grid) or close the grid contactor over signed v1r, with
        Tesla's setIslandMode command. Tesla's cloud API has no call for it;
        a cloud-only entry sends the same command through Tesla's cloud
        relay (option)."""
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r" or not self.off_grid_supported:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="off_grid_needs_v1r")
        kind = "go_off_grid" if off_grid else "reconnect_grid"

        def send(target: Any) -> Any:
            return target.go_off_grid(confirm=True) if off_grid else target.reconnect_grid()

        result: dict[str, Any] | None
        try:
            if self.cloud_only:
                kind = f"{kind}_cloud"
                result = self._send_relay(kind, send)
            else:
                result = send(pw)
            self._note_command(kind, ok=bool(result))
        except HomeAssistantError:
            raise  # through Tesla's cloud: no cloud backup, or Remote Service Access
        except Exception as err:  # noqa: BLE001
            self._command_error("Go off-grid" if off_grid else "Grid reconnect", err, kind)
            result = None
        if not result:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="contactor_refused")
        _LOGGER.warning("%s requested (gateway result %s)",
                        "Go off-grid" if off_grid else "Grid reconnect", result.get("result"))
        return result

    def _send_black_start(self) -> None:
        """Tesla's black start request: it asks the gateway to start the
        off-grid transition now. For one that accepted go off-grid and
        stayed on the grid (off_grid.py). Signed v1r to the gateway itself
        only: not tested on hardware, so not through Tesla's cloud relay."""
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r" or self.cloud_only:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="black_start_needs_local")
        try:
            pw.request_black_start(confirm=True)
        except Exception as err:  # noqa: BLE001
            self._command_error("Black start", err, "black_start")
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="contactor_refused") from err
        self._note_command("black_start")
        _LOGGER.warning("Black start requested")

    def _read_grid_status(self) -> str | None:
        """UP, DOWN or SYNCING, read straight from the gateway."""
        pw = self._pw
        if pw is None:
            return None
        status: str | None = pw.grid_status()
        return status

    async def async_send_island(self, off_grid: bool) -> dict[str, Any]:
        result: dict[str, Any] = await self._async_gateway_command(self._send_island, off_grid)
        return result

    async def async_send_black_start(self) -> None:
        await self.hass.async_add_executor_job(self._send_black_start)

    async def async_read_grid_status(self) -> str | None:
        try:
            return await self.hass.async_add_executor_job(self._read_grid_status)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Grid status read failed: %s", err)
            return None

    async def async_set_storm_watch(self, enabled: bool) -> None:
        await self.hass.async_add_executor_job(self._set_storm_watch, enabled)
        await self.async_request_refresh()

    async def async_set_off_grid_reserve(self, percent: float) -> None:
        await self.hass.async_add_executor_job(self._set_off_grid_reserve, percent)
        await self.async_request_refresh()

    async def async_max_backup(self, minutes: int | None) -> None:
        await self._async_gateway_command(self._max_backup, minutes)
        await self.async_refresh()

    async def _async_gateway_command(self, send: Callable[..., Any], *args: Any) -> Any:
        """A max backup or grid contactor command. After one that went
        through Tesla's cloud (cloud only), the Remote Service Access repair
        and the window opened here are kept as after a battery command."""
        try:
            result = await self.hass.async_add_executor_job(send, *args)
        except HomeAssistantError as err:
            if self.cloud_only:
                self._remote_service_refused(err)
                self._save_remote_service()
            raise
        if self.cloud_only:
            self._save_remote_service()
        return result

    def _command_relay(self) -> Any:
        """The gateway through Tesla's cloud relay with commands allowed, for
        a battery command the firmware refuses locally. Built once, through
        the Owner API when it's signed in (its requests are free), else the
        first cloud backup that works."""
        backends = sorted((b for b in self.backends if not b.failing), key=lambda b: b.name != BACKEND_OWNER)
        if not backends:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_cloud_no_backup")
        backend = backends[0]
        if self._relay_pw is None or self._relay_backend != backend.name:
            api, site_id = backend.get_client().relay_api()
            self._relay_pw = RelayPowerwall(self.hass, api=api, site_id=site_id, rsa_key_path=self._rsa_key_path,
                                            din=self.din or "", allow_commands=True)
            self._relay_backend = backend.name
            _LOGGER.debug("Cloud relay for battery commands through %s", backend.label)
        return self._relay_pw

    def _send_relay(self, kind: str, call: Callable[[Any], Any]) -> Any:
        """A max backup or grid contactor command of a cloud-only entry,
        through Tesla's cloud relay with the key. It's sent as it is: the
        gateway took a max backup command from Tesla with Remote Service
        Access off. Only when it answers that the access is off (code 21) is
        the access opened here, as for a battery dispatch, and the command
        sent once more; the window is closed again after the next read."""
        try:
            return call(self._command_relay())
        except GatewayRejectedError as err:
            if err.code != GATEWAY_REMOTE_ACCESS_DISABLED:
                raise
            self._note_command(kind, err)
        # The poll's reading may be minutes old: read it now, and keep the
        # window through the second try (_track_remote_service).
        self._remote_service_at = None
        self._dispatch_sent_at = time.monotonic()
        self._remote_service_for_cloud()
        try:
            return call(self._command_relay())
        except GatewayRejectedError as err:
            if err.code != GATEWAY_REMOTE_ACCESS_DISABLED:
                raise
            self._note_command(kind, err)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key=REMOTE_SERVICE_KEY,
                                     translation_placeholders={"reason": scrub(err.message)}) from err

    def _send_cloud(self, kind: str, refusal: GatewayRejectedError | None,
                    call: Callable[[Any], Any]) -> dict[str, Any]:
        """A battery command the firmware refused locally (#52), sent again
        through Tesla's cloud relay with the same key (option): the gateway
        takes it from Tesla while Remote Service Access is on in the Tesla
        app. The local refusal still counts (async_send_* keeps the repair).
        No refusal: a cloud-only entry, which sends every command this way."""
        self._pending_refusal = self._not_granted_error(refusal) if refusal is not None else None
        try:
            with self._remote_service_lock:
                self._remote_service_for_cloud()
                result = call(self._command_relay())
                self._cloud_dispatch_at = time.monotonic() if kind == "dispatch" and result else None
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001
            self._note_command(f"{kind}_cloud", err)
            if isinstance(err, GatewayRejectedError) and err.code == GATEWAY_REMOTE_ACCESS_DISABLED:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key=REMOTE_SERVICE_KEY,
                                         translation_placeholders={"reason": scrub(err.message)}) from err
            _LOGGER.warning("Battery %s through Tesla's cloud failed (%s: %s)", kind, type(err).__name__, scrub(err))
            reason = f"{type(err).__name__}: {scrub(err)}"
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_cloud_failed",
                                     translation_placeholders={"reason": reason}) from err
        self._note_command(f"{kind}_cloud", ok=bool(result))
        if not result:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_cloud_failed",
                                     translation_placeholders={"reason": "no acknowledgement from the gateway"})
        return {**result, "via": "cloud"} if isinstance(result, dict) else {"accepted": True, "via": "cloud"}

    def _send_dispatch(self, power_watts: float, duration_seconds: int) -> dict[str, Any]:
        """One timed battery setpoint over signed v1r; through Tesla's cloud
        relay when the firmware refuses it locally and the option is on."""
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_needs_v1r")
        if self.relay_dispatch:
            return self._send_cloud("dispatch", None,
                                    lambda relay: relay.dispatch_battery_power(power_watts, duration_seconds))
        result: dict[str, Any] | None
        try:
            result = pw.dispatch_battery_power(power_watts, duration_seconds)
        except ValueError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_invalid",
                                     translation_placeholders={"error": str(err)}) from err
        except Exception as err:  # noqa: BLE001
            if _not_granted(err):
                self._note_command("dispatch", err)
                if self.dispatch_cloud:
                    return self._send_cloud("dispatch", err,
                                            lambda relay: relay.dispatch_battery_power(power_watts, duration_seconds))
                raise self._not_granted_error(err) from err
            # The gateway refused it, or didn't answer (it dropped the
            # connection, say): one kind of error for callers, with the
            # reason, and a session's renewals count it.
            self._command_error("Battery dispatch", err, "dispatch")
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="dispatch_refused_reason",
                translation_placeholders={"reason": f"{type(err).__name__}: {err}"}) from err
        self._note_command("dispatch", ok=bool(result))
        if not result:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_refused")
        return result

    def _send_resume(self) -> dict[str, Any]:
        pw = self._pw
        if pw is None or getattr(pw, "tedapi_mode", None) != "v1r":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="dispatch_needs_v1r")
        if self.relay_dispatch:
            return self._send_cloud("resume", None, lambda relay: relay.resume_battery_operation())
        result: dict[str, Any] | None
        try:
            result = pw.resume_battery_operation()
        except Exception as err:  # noqa: BLE001
            if _not_granted(err):
                self._note_command("resume", err)
                if self.dispatch_cloud:
                    return self._send_cloud("resume", err, lambda relay: relay.resume_battery_operation())
                raise self._not_granted_error(err) from err
            self._command_error("Battery resume", err, "resume")
            result = None
        else:
            self._note_command("resume", ok=bool(result))
        if not result:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="resume_refused")
        return result

    def _not_granted_error(self, err: GatewayRejectedError) -> HomeAssistantError:
        firmware: Any = split_version(self.firmware_version)[0] if self.firmware_version else "?"
        return HomeAssistantError(translation_domain=DOMAIN, translation_key=NOT_GRANTED_KEY,
                                  translation_placeholders={"firmware": firmware, "reason": err.message})

    async def async_send_dispatch(self, power_watts: float, duration_seconds: int) -> dict[str, Any]:
        self._dispatch_sent_at = time.monotonic()
        try:
            result = await self.hass.async_add_executor_job(self._send_dispatch, power_watts, duration_seconds)
        except HomeAssistantError as err:
            self._command_failed(err, "battery dispatch")
            raise
        self._command_went(result, "battery dispatch")
        return result

    async def async_send_resume(self) -> dict[str, Any]:
        try:
            result = await self.hass.async_add_executor_job(self._send_resume)
        except HomeAssistantError as err:
            self._command_failed(err, "battery resume")
            raise
        self._command_went(result, "battery resume")
        # Nothing of ours runs any more: a window opened here isn't needed
        # (unless a new dispatch goes through the cloud before it's closed).
        self._cloud_dispatch_at = None
        await self.async_close_remote_service()
        return result

    @callback
    def _command_failed(self, err: HomeAssistantError, command: str) -> None:
        """The repairs after a refused battery command: the firmware's local
        refusal (also behind a failed cloud try), and Tesla's cloud not
        passing it on while Remote Service Access is off."""
        refusal, self._pending_refusal = self._pending_refusal, None
        self._commands_refused(refusal or err, command)
        self._remote_service_refused(err)
        self._save_remote_service()

    @callback
    def _command_went(self, result: dict[str, Any], command: str) -> None:
        """After an accepted battery command: locally, the firmware allows
        them (again); through Tesla's cloud, the local refusal stands."""
        refusal, self._pending_refusal = self._pending_refusal, None
        self._save_remote_service()
        if result.get("via") != "cloud":
            self.dispatch_via_cloud = False
            self._commands_allowed("accepted again")
            return
        if refusal is not None:
            self._commands_refused(refusal, command)
        if not self.dispatch_via_cloud and not self.relay_dispatch:
            _LOGGER.warning("Battery commands go through Tesla's cloud (%s) while the firmware refuses them "
                            "from this key", self._relay_backend)
        self.dispatch_via_cloud = True
        self._remote_service_ok()

    @property
    def _remote_service_issue_id(self) -> str:
        return f"remote_service_needed_{self.config_entry.entry_id}"

    @callback
    def _remote_service_refused(self, err: HomeAssistantError) -> None:
        """Tesla's cloud couldn't pass the command to the gateway: Remote
        Service Access is off in the Tesla app (repair, until a command
        goes through or the gateway reports it on)."""
        if err.translation_key != REMOTE_SERVICE_KEY:
            return
        if not self.remote_service_needed:
            _LOGGER.warning("Tesla's cloud can't pass battery commands to the Powerwall: turn on Remote Service "
                            "Access in the Tesla app (Settings → Manage Access)")
        self.remote_service_needed = True
        ir.async_create_issue(self.hass, DOMAIN, self._remote_service_issue_id, is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="remote_service_needed")

    @callback
    def _remote_service_ok(self) -> None:
        if not self.remote_service_needed:
            return
        self.remote_service_needed = False
        ir.async_delete_issue(self.hass, DOMAIN, self._remote_service_issue_id)

    @callback
    def _track_remote_service(self, data: dict[str, Any]) -> None:
        grant = data.get("remote_service")
        if isinstance(grant, dict) and grant.get("enabled"):
            self._remote_service_ok()
        # A window opened here with no battery command running any more
        # (the last one has run out, or Home Assistant restarted): closed.
        if self.remote_service_opened is not None and (
                self._dispatch_sent_at is None
                or time.monotonic() - self._dispatch_sent_at > DISPATCH_CLOUD_CHUNK_SECONDS):
            self.hass.async_create_task(self.async_close_remote_service())

    @staticmethod
    def _read_site_health(pw: Any) -> dict[str, Any] | None:
        """The gateway's health flags, from the status the readings before
        it came from (the client keeps it for a moment: no request of its
        own). None when the status has none, or isn't given."""
        try:
            return site_health(pw.get_status())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Site health not read: %s", scrub(err))
            return None

    def _read_remote_service(self, pw: Any) -> dict[str, Any] | None:
        """Remote Service Access (Tesla app → Settings → Manage Access) as the
        gateway reports it in its status: whether Tesla's cloud may send it
        commands, and until when. Read every REMOTE_SERVICE_SECONDS at most
        over the signed connection; the last answer is kept between reads."""
        if getattr(pw, "tedapi_mode", None) != MODE_V1R:
            return None
        now = time.monotonic()
        if self._remote_service_at is not None and now - self._remote_service_at < REMOTE_SERVICE_SECONDS:
            return self._remote_service
        try:
            self._remote_service = remote_service(pw.get_device_controller())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Remote Service Access not read: %s", scrub(err))
            return self._remote_service
        self._remote_service_at = now
        return self._remote_service

    def _fresh_remote_service(self, pw: Any) -> dict[str, Any] | None:
        """Remote Service Access for a command about to go through Tesla's
        cloud: the last answer if it's at most REMOTE_SERVICE_FRESH_SECONDS
        old, else read now. None when the gateway can't say."""
        now = time.monotonic()
        # A cloud-only entry reads it through Tesla too, each read a request
        # (which may be billed on a Tesla Fleet app): the poll's answer is
        # fresh enough.
        fresh = REMOTE_SERVICE_SECONDS if self.cloud_only else REMOTE_SERVICE_FRESH_SECONDS
        if self._remote_service_at is not None and now - self._remote_service_at < fresh:
            return self._remote_service
        try:
            grant = remote_service(pw.get_device_controller())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Remote Service Access not read before a cloud command: %s", scrub(err))
            return None
        self._remote_service, self._remote_service_at = grant, now
        return grant

    def remote_service_ours(self, grant: dict[str, Any] | None) -> bool:
        """Whether the open window the gateway reports is the one opened
        here: it ends when ours does. A window opened again elsewhere (the
        Tesla app) ends at another time and is the user's."""
        opened = dt_util.parse_datetime(self.remote_service_opened or "")
        expires = dt_util.parse_datetime(str((grant or {}).get("expires") or ""))
        return (opened is not None and expires is not None and bool((grant or {}).get("enabled"))
                and abs((expires - opened).total_seconds()) <= 5)

    def _remote_service_for_cloud(self) -> None:
        """Before a battery command goes through Tesla's cloud: Remote
        Service Access has to be on for the gateway to take it. Off: opened
        here for REMOTE_SERVICE_OPEN_SECONDS, and again when that window is
        about to end. A window opened elsewhere is left as it is (opening
        would shorten it), and when the gateway can't say the command is
        sent anyway: its refusal (code 21) then raises the repair."""
        grant = self._fresh_remote_service(self._pw)
        if not isinstance(grant, dict) or grant.get("enabled") is None:
            return
        expires = dt_util.parse_datetime(str(grant.get("expires") or ""))
        now = dt_util.utcnow()
        if grant["enabled"] and (expires is None or expires > now):
            if not self.remote_service_ours(grant):
                self.remote_service_opened = None  # the user's window
                return
            if expires is not None and (expires - now).total_seconds() >= REMOTE_SERVICE_REOPEN_SECONDS:
                return
        again = self.remote_service_opened is not None
        try:
            access = self._configure_remote_service(
                "remote_service_open", lambda pw: pw.open_remote_service_access(REMOTE_SERVICE_OPEN_SECONDS))
        except HomeAssistantError:
            raise
        except Exception as err:  # noqa: BLE001
            self.remote_service_opened = None
            reason = ("Remote Service Access is off and couldn't be opened from here "
                      f"({type(err).__name__}: {scrub(err)})")
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key=REMOTE_SERVICE_KEY,
                                     translation_placeholders={"reason": reason}) from err
        ends = getattr(access, "expires", None) or now + timedelta(seconds=REMOTE_SERVICE_OPEN_SECONDS)
        self.remote_service_opened = ends.astimezone(UTC).isoformat()
        self._remote_service = {"enabled": True, "expires": self.remote_service_opened}
        self._remote_service_at = time.monotonic()
        self._remote_service_close_failed = False
        _LOGGER.log(logging.INFO if again else logging.WARNING,
                    "Remote Service Access %s for %d minutes (until %s), so Tesla's cloud can pass battery "
                    "commands to the Powerwall; it's closed again when they end",
                    "opened again" if again else "was off: opened", REMOTE_SERVICE_OPEN_SECONDS // 60,
                    self.remote_service_opened)

    def _configure_remote_service(self, kind: str, call: Callable[[Any], Any]) -> Any:
        """Open or close Remote Service Access over the signed connection,
        and when the gateway refuses that or doesn't answer, once through
        Tesla's cloud relay."""
        if not self.cloud_only:  # a cloud-only entry has no local connection to try
            try:
                access = call(self._pw)
            except Exception as err:  # noqa: BLE001
                self._note_command(kind, err)
                _LOGGER.debug("%s over the signed connection failed (%s: %s); trying through Tesla's cloud",
                              kind, type(err).__name__, scrub(err))
            else:
                self._note_command(kind)
                return access
        try:
            access = call(self._command_relay())
        except HomeAssistantError:
            raise  # no cloud backup to send it through
        except Exception as cloud_err:
            self._note_command(f"{kind}_cloud", cloud_err)
            raise
        self._note_command(f"{kind}_cloud")
        return access

    def _close_remote_service(self) -> None:
        """Close the window opened here, if the gateway still reports that
        one. Any other window is left alone."""
        with self._remote_service_lock:
            sent = self._cloud_dispatch_at
            if sent is not None and time.monotonic() - sent <= DISPATCH_CLOUD_CHUNK_SECONDS:
                return  # a dispatch went through the cloud since the close was asked for
            self._close_remote_service_now()

    def _close_remote_service_now(self) -> None:
        opened = dt_util.parse_datetime(self.remote_service_opened or "")
        now = dt_util.utcnow()
        if opened is None or opened <= now:
            self.remote_service_opened = None  # it has ended by itself
            return
        pw = self._pw
        if self._remote_service_close_failed or pw is None or getattr(pw, "tedapi_mode", None) != MODE_V1R:
            return
        try:
            grant = remote_service(pw.get_device_controller())
        except Exception as err:  # noqa: BLE001
            # Whose window it is can't be told: tried again after the next
            # full read, and it ends by itself in any case.
            _LOGGER.debug("Remote Service Access not read before closing it: %s", scrub(err))
            return
        self._remote_service, self._remote_service_at = grant, time.monotonic()
        if not self.remote_service_ours(grant):
            # Closed already, or opened again elsewhere: not ours any more.
            self.remote_service_opened = None
            return
        try:
            self._configure_remote_service("remote_service_close", lambda pw: pw.close_remote_service_access())
        except Exception as err:  # noqa: BLE001
            self._remote_service_close_failed = True
            _LOGGER.warning("Remote Service Access couldn't be closed (%s: %s); it ends by itself at %s",
                            type(err).__name__, scrub(err), self.remote_service_opened)
            return
        self.remote_service_opened = None
        self._remote_service = {"enabled": False, "expires": now.isoformat()}
        _LOGGER.warning("Remote Service Access closed again: no battery command runs through Tesla's cloud "
                        "any more")

    async def async_close_remote_service(self) -> None:
        """Close the Remote Service Access window opened here, once nothing
        needs it. Never one opened in the Tesla app."""
        if self.remote_service_opened is None or self._remote_service_closing:
            return
        self._remote_service_closing = True
        try:
            await self.hass.async_add_executor_job(self._close_remote_service)
        finally:
            self._remote_service_closing = False
        self._save_remote_service()

    @callback
    def _save_remote_service(self) -> None:
        """The window opened here survives a restart (it's closed after it)."""
        if self.remote_service_opened != self._remote_service_saved:
            self._remote_service_saved = self.remote_service_opened
            self._store.async_delay_save(self._state_to_save, 1)

    @property
    def _commands_issue_id(self) -> str:
        return f"battery_commands_not_granted_{self.config_entry.entry_id}"

    def _commands_refused(self, err: HomeAssistantError, command: str) -> None:
        """A repair while the firmware refuses battery commands from this key
        (#52); an accepted command or a firmware update clears it."""
        if err.translation_key != NOT_GRANTED_KEY:
            return
        placeholders = err.translation_placeholders or {}
        firmware = placeholders.get("firmware", "?")
        if self.commands_refused is None:
            _LOGGER.warning("Powerwall firmware %s refuses %s from this key (%s). Settings changes are not "
                            "affected; the diagnostics download lists the gateway's answer to each command",
                            firmware, command, scrub(placeholders.get("reason", "?")))
        self.commands_refused = firmware
        ir.async_create_issue(self.hass, DOMAIN, self._commands_issue_id, is_fixable=False,
                              severity=ir.IssueSeverity.WARNING, translation_key=NOT_GRANTED_KEY,
                              translation_placeholders={"firmware": firmware})

    def _commands_allowed(self, why: str) -> None:
        self.dispatch_via_cloud = False
        if self.commands_refused is None:
            return
        self.commands_refused = None
        _LOGGER.info("Battery commands: %s; the repair is cleared", why)
        ir.async_delete_issue(self.hass, DOMAIN, self._commands_issue_id)

    async def async_set_mode(self, mode: str) -> None:
        await self.hass.async_add_executor_job(self._set_mode, mode)
        await self.async_request_refresh()

    async def async_set_reserve(self, reserve: float, *, by_dispatch: bool = False) -> None:
        """by_dispatch: a dispatch session's fallback through the reserve
        (2.11.0) writes it; any other write makes it the user's setting, so
        the session no longer puts the earlier value back."""
        if not by_dispatch and self.reserve_by_dispatch is not None:
            self.set_reserve_by_dispatch(None)
        await self.hass.async_add_executor_job(self._set_reserve, reserve)
        await self.async_request_refresh()

    @callback
    def set_reserve_by_dispatch(self, before: int | None) -> None:
        """The backup reserve a dispatch session's fallback is to put back
        (None: nothing to put back). Saved: a restart puts it back too."""
        if self.reserve_by_dispatch != before:
            self.reserve_by_dispatch = before
            self._store.async_delay_save(self._state_to_save, 1)

    async def async_set_grid_charging(self, enabled: bool, *, by_dispatch: bool = False) -> None:
        if not by_dispatch and self.grid_charging_by_dispatch:
            self.set_grid_charging_by_dispatch(False)  # the user's setting from now on

        async def write() -> None:
            await self.hass.async_add_executor_job(self._set_grid_charging, enabled)
            self._grid_charging_written = (bool(enabled), time.monotonic())
            if by_dispatch:
                self.set_grid_charging_by_dispatch(bool(enabled))

        # The write goes on in its worker thread when the caller is cancelled
        # (a script stopped, an automation restarted). What follows it must
        # too: a dispatch that turned Grid charging on has to know, or it
        # never turns it off again.
        task = self.hass.async_create_task(write(), eager_start=True)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                task.add_done_callback(_log_late_write_error)
            raise
        await self.async_request_refresh()

    def grid_charging_now(self) -> bool | None:
        """Grid charging as last written here if that was in the last
        minute (the reading may not show it yet), else as last read."""
        written = self._grid_charging_written
        if written is not None and time.monotonic() - written[1] < 60:
            return written[0]
        return (self.data or {}).get("grid_charging")

    @callback
    def set_grid_charging_by_dispatch(self, value: bool) -> None:
        if self.grid_charging_by_dispatch != value:
            self.grid_charging_by_dispatch = value
            self._store.async_delay_save(self._state_to_save, 1)

    async def async_set_grid_export(self, mode: str) -> None:
        await self.hass.async_add_executor_job(self._set_grid_export, mode)
        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------

    async def async_load_state(self) -> None:
        """Alert start times and the wanted settings survive restarts."""
        stored = await self._store.async_load() or {}
        self.wanted["grid_export"] = stored.get("export_wanted")
        self.wanted["grid_charging"] = stored.get("grid_charging_wanted")
        self.wanted[TOU_STRATEGY] = stored.get("tou_strategy_wanted")
        self.grid_charging_by_dispatch = stored.get("grid_charging_by_dispatch") is True
        before = stored.get("reserve_by_dispatch")
        self.reserve_by_dispatch = (int(before) if isinstance(before, (int, float)) and not isinstance(before, bool)
                                    else None)
        opened = stored.get("remote_service_opened")
        self.remote_service_opened = self._remote_service_saved = (
            opened if isinstance(opened, str) and dt_util.parse_datetime(opened) is not None else None)
        self.alerts.restore(stored.get("alerts") or {})
        self.calibration.restore(stored.get("calibration") or {})
        self.outages.restore(stored.get("outages") or {})
        self.firmware.restore(stored.get("firmware") or {})
        self.daily.restore(stored.get("daily") or {})
        # The counters before the restart, so a lower first reading is checked too.
        for key, kwh in self.daily.last.items():
            if self.counters_supported and key in ENERGY_COUNTERS and kwh > 0:
                self._energy_last.setdefault(key, kwh)
        self.battery_net.restore(stored.get("battery_net") or {})
        self.grid_check.restore(stored.get("grid_check") or {})
        self.flows.restore(stored.get("flows") or {})
        self.capacity_trend.restore(stored.get("capacity_trend") or {})
        self.capacity_drops.restore(stored.get("capacity_drops") or {})
        # Repairs a reload left showing: known again, so they clear when the
        # capacity is back. After a restart they are raised again instead.
        self._drop_issues = {issue_id for (domain, issue_id), issue in ir.async_get(self.hass).issues.items()
                             if domain == DOMAIN and issue.active
                             and issue_id.startswith(f"battery_capacity_drop_{self.config_entry.entry_id}_")}
        self.cloud_counters.restore(stored.get("cloud_energy") or {})
        answered = stored.get("wifi_fallback_answered")
        self._fallback_answered = answered if isinstance(answered, str) else None
        names = stored.get("pack_names")
        self._pack_names = {str(k): str(v) for k, v in names.items()} if isinstance(names, dict) else {}
        # When the gateway last answered and the settings it gave (2.9.0):
        # shown while it can't be reached, also right after a restart.
        read_at = dt_util.parse_datetime(str(stored.get("last_local_read") or ""))
        self.last_local_read = read_at if read_at is not None and read_at.tzinfo is not None else None
        settings = stored.get("last_known_settings")
        if isinstance(settings, dict):
            self.last_known_settings = {key: settings.get(key) for key in LAST_KNOWN_SETTINGS if key in settings}

    async def async_save_state(self) -> None:
        """Save now, when the entry unloads or Home Assistant stops. The
        delayed save only follows full reads, so without this the energy flows
        counted on fast polls since the last one would be lost, and the flow
        counters would go back a little after every reload or restart."""
        await self._store.async_save(self._state_to_save())

    def _state_to_save(self) -> dict[str, Any]:
        return {"export_wanted": self.wanted["grid_export"],
                "grid_charging_wanted": self.wanted["grid_charging"],
                "tou_strategy_wanted": self.wanted[TOU_STRATEGY],
                "grid_charging_by_dispatch": self.grid_charging_by_dispatch,
                "reserve_by_dispatch": self.reserve_by_dispatch,
                "remote_service_opened": self.remote_service_opened,
                "alerts": self.alerts.as_dict(),
                "calibration": self.calibration.as_dict(),
                "outages": self.outages.as_dict(),
                "firmware": self.firmware.as_dict(),
                "daily": self.daily.as_dict(),
                "battery_net": self.battery_net.as_dict(),
                "grid_check": self.grid_check.as_dict(),
                "flows": self.flows.as_dict(),
                "capacity_trend": self.capacity_trend.as_dict(),
                "capacity_drops": self.capacity_drops.as_dict(),
                "cloud_energy": self.cloud_counters.as_dict(),
                "pack_names": dict(self._pack_names),
                "wifi_fallback_answered": self._fallback_answered,
                "last_local_read": self.last_local_read.isoformat() if self.last_local_read else None,
                "last_known_settings": self.last_known_settings}

    async def _async_update_data(self) -> dict[str, Any]:
        self._polling = True
        self._poll_done.clear()
        try:
            return await self._async_poll()
        finally:
            self._polling = False
            self._poll_done.set()

    async def async_read_battery_level(self, timeout: float) -> bool:
        """One extra read of the battery level on the gateway connection in
        use, for a battery dispatch that would otherwise stop on an old one.
        A poll already running is waited for instead (no second read beside
        it). Only while the gateway answers (the last poll read it); never a
        new login. True when it gave a level: battery_level_at is then now,
        and listeners (the dispatch's limit check) see it."""
        if self._polling:
            before = self.battery_level_at
            try:
                async with asyncio.timeout(timeout):
                    await self._poll_done.wait()
            except TimeoutError:
                return False
            return self.battery_level_at is not None and self.battery_level_at != before
        pw = self._pw
        if pw is None or not self.last_update_success or not (self.data or {}).get("local_ok"):
            return False
        try:
            async with asyncio.timeout(timeout):
                soe = await self.hass.async_add_executor_job(pw.level)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Extra battery level read failed: %s", scrub(err))
            return False
        if not isinstance(soe, (int, float)) or isinstance(soe, bool):
            return False
        soe_value = round(soe, 1)
        self.battery_level_at = dt_util.utcnow()
        self.data = {**(self.data or {}), "battery_soe": soe_value, "battery_level": app_soc(soe_value)}
        self.async_update_listeners()
        return True

    @callback
    def sample_loop_lag(self) -> None:
        """How late the event loop runs a callback asked for now: a busy Home
        Assistant, told apart from a slow gateway."""
        loop = self.hass.loop
        asked = loop.time()
        loop.call_soon(lambda: self.read_times.loop_lag(time.monotonic(), loop.time() - asked))

    async def _async_read_local(self) -> dict[str, Any]:
        """One poll of the gateway. While it can't be reached: the read-only
        Wi-Fi readings (a refused key), or the settings from the cloud
        backup; without either, the gateway's error."""
        kind = "full" if self._full_due() else "fast"
        started = time.monotonic()
        self.sample_loop_lag()
        try:
            if self._pw is None:
                self._pw = await self.hass.async_add_executor_job(self._init_powerwall)
            data = await self.hass.async_add_executor_job(self._fetch_all)
        except Exception as err:
            self.read_times.read(time.monotonic(), kind, time.monotonic() - started, ok=False,
                                 timeout=is_timeout(err))
            key_refused = _key_refused(self._pw)
            self._pw = None
            self._full_at = None  # a full read first once it answers again
            wrong = isinstance(err, WrongGateway)
            if wrong:
                # Not this Powerwall: its answers say nothing about our
                # password or key, and nothing is read from it.
                self._sync_wrong_gateway(True)
            else:
                await self._async_note_local_failure(key_refused, isinstance(err, CustomerLoginRequiredError))
            readonly = (await self.hass.async_add_executor_job(self._fetch_readonly)
                        if self._readonly_wanted() and not wrong else None)
            if readonly is not None:
                data = readonly
                if not self._readonly:
                    self._readonly = True
                    _LOGGER.warning("%s: the Powerwall refuses the key; readings come over its Wi-Fi "
                                    "(read-only) until access is set up again", self._log_name)
            else:
                if not (self.cloud_enabled and self.din):
                    raise
                data = await self.hass.async_add_executor_job(self._fetch_cloud_only)
                if data.get("control_source") is None:
                    raise
                if not self._gateway_down:
                    self._gateway_down = True
                    _LOGGER.warning("%s: the gateway can't be reached (%s); readings are unavailable "
                                    "and settings use the cloud backup", self._log_name, scrub(err))
        else:
            held = bool(data.get("held"))
            self.read_times.read(time.monotonic(), "full" if data.get("full_read", True) else "fast",
                                 time.monotonic() - started, ok=not held,
                                 path=None if held else self._connection_path(data))
            self._sync_wrong_gateway(False)
            self._password_refused = self._key_refused = 0
            self._key_refused_now = False
            self._readonly_pw = None
            if self._readonly:
                self._readonly = False
                _LOGGER.info("%s: the Powerwall accepts the key again", self._log_name)
            if self._gateway_down:
                self._gateway_down = False
                _LOGGER.info("%s: the gateway answers again", self._log_name)
        return data

    async def _async_read_cloud(self) -> dict[str, Any]:
        """Cloud only: the settings from Tesla's cloud. The readings its live
        status has are added afterwards (_async_cloud_live)."""
        data = await self.hass.async_add_executor_job(self._fetch_cloud_only)
        if data.get("control_source") is None:
            raise HomeAssistantError("Tesla's cloud didn't answer")
        return data

    async def _async_poll(self) -> dict[str, Any]:
        try:
            data = await (self._async_read_local() if self.gateway_readings else self._async_read_cloud())
        except Exception as err:
            self._pw = None
            self._full_at = None
            self.connection_path = PATH_NONE
            self._sync_cloud_issue()
            # The option is on, or this entry is cloud-only: don't leave the
            # missing-follower repair up when this poll never read the gateway.
            if self._suppress_follower_issue():
                self._drop_follower_issue()
            raise UpdateFailed(f"Powerwall update failed: {scrub(err)}") from err

        self.connection_path = self._connection_path(data)
        if data.get("local_ok"):
            self.last_local_read = dt_util.utcnow()
            if data.get("full_read", True) and data.get("control_source") == "local":
                self.last_known_settings = {
                    "operation_mode": data.get("operation_mode"), "backup_reserve": data.get("reserve"),
                    "grid_charging": data.get("grid_charging"), "grid_export": data.get("grid_export"),
                    "read_at": self.last_local_read.isoformat()}

        if data.get("din"):
            self.din = data["din"]
        if data.get("firmware_version"):
            self.firmware_version = data["firmware_version"]
        if data.get("local_ok") and not data.get("held") and data.get("grid_status") in GATEWAY_GRID_STATUSES:
            self.grid_status_at = dt_util.utcnow()
        data["grid_status_read_at"] = self.grid_status_at.isoformat() if self.grid_status_at else None
        data["grid_status_source"] = "local" if data.get("local_ok") else "cloud"
        if data.get("local_ok"):
            if data.get("battery_level") is not None and not data.get("held"):
                self.battery_level_at = dt_util.utcnow()
            self.model = detect_model(self.din, data.get("packs"))
            if data.get("full_read", True):  # it counts polls: full reads only
                self._sync_follower_issue(data.get("missing_powerwalls"))
        elif self._suppress_follower_issue():
            # Cloud-only, or the option is on while the gateway isn't read:
            # nothing here will see the followers come back.
            self._drop_follower_issue()
        self._schedule_fallback_check()
        due = [backend for backend in self.backends if self._cloud_check_due(backend)]
        if due:
            for backend in due:
                backend.check_at = time.monotonic()
            await self.hass.async_add_executor_job(self._check_cloud, due)
        data["cloud_extras"] = await self.hass.async_add_executor_job(self._cloud_extras) if self.backends else {}
        data["extras_updated"] = data["cloud_extras"].get("updated")
        if self.cloud_only and not data.get("local_ok"):
            # Without the gateway, the site info's firmware version is the
            # one shown (the device page, the Firmware version sensor).
            version = data["cloud_extras"].get("firmware_version")
            if version:
                self.firmware_version = version
            if self.firmware_version:
                data["firmware_version"], data["firmware_source"] = self.firmware_version, "cloud"
        storm = data["cloud_extras"].get("storm_active")
        if storm is not None:
            # Storm Watch started or ended: read the gateway's backup events
            # on the next poll, not up to 5 minutes later. The last list
            # stays in use if that read fails.
            if (self._storm_active is not None and storm != self._storm_active
                    and self._backup_events is not None):
                self._backup_events = (float("-inf"), self._backup_events[1])
            self._storm_active = storm
        await self._async_cloud_live(data)
        await self._async_cloud_energy(data)
        await self._async_cloud_outages(data)
        await self._async_cloud_vpp(data)
        await self._async_cloud_app_figures(data)
        await self._async_cloud_charging(data)
        now = time.monotonic()
        check_due = self._tariff_check_at is not None and now >= self._tariff_check_at
        if self.tariff_enabled and (check_due or self._tariff_at is None or now - self._tariff_at >= TARIFF_SECONDS):
            self._tariff_at = now
            try:
                await self.async_read_tariff()
            except HomeAssistantError as err:
                _LOGGER.debug("Tesla tariff read failed: %s", err)
                if check_due:  # try the pending check again later, not every poll
                    self._tariff_check_at = now + TARIFF_PENDING_SECONDS
            else:
                self._check_tariff_write()
        await self._async_extras(data)
        self._process_alerts(data)
        self._track_outages(data)
        self._track_daily(data)
        self._track_flows(data)
        self._track_wear(data)
        self._track_firmware(data)
        self._track_remote_service(data)
        self._check_cloud_writes(data)
        self._sync_cloud_issue()
        for key in (*DROPPABLE_SETTINGS, TOU_STRATEGY):
            data[f"{key}_restores"] = self.restores[key]
            data[f"{key}_last_restored"] = self.last_restored[key]
        data["health"] = await self._async_health(data)
        self._sync_device()
        if data.get("full_read", True):
            # Not on fast polls: each call puts the save off again, so polls
            # closer together than the delay would never let it happen.
            self._store.async_delay_save(self._state_to_save, 10)
        return data

    def _components_wanted(self) -> bool:
        """Once after a start, which makes the entities (off by default),
        then only while one of them is enabled."""
        if not self.extras.components_read:
            return True
        prefix = f"{self.din or self.config_entry.entry_id}_"
        entities = er.async_entries_for_config_entry(er.async_get(self.hass), self.config_entry.entry_id)
        return any(not entity.disabled and component_key(entity.unique_id.removeprefix(prefix))
                   for entity in entities)

    async def _async_extras(self, data: dict[str, Any]) -> None:
        """Network status, registered keys, calibration delay and (when the
        poll doesn't read the gateway's config) site limits: read every
        EXTRAS_SECONDS while the gateway answers; the last values otherwise."""
        extras = self.extras
        # Not over the read-only Wi-Fi client: these reads need the key.
        if data.get("local_ok") and not data.get("readonly") and extras.due():
            try:
                await extras.async_read(limits=data.get("site_limits") is None,
                                        components=self._components_wanted())
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Gateway extras read failed: %s", err)
        data["network"] = extras.network
        data["registered_keys"] = extras.keys
        data["calibration_delay"] = extras.calibration
        data["firmware_updating"] = extras.firmware_updating
        data["components"] = extras.components
        data["load_programs"] = extras.programs
        if data.get("site_limits") is None:
            if self.cloud_only:
                # The site info has the limits too (read-only there).
                data["site_limits"] = (data.get("cloud_extras") or {}).get("site_limits")
                if data["site_limits"] is not None:
                    data["site_limits_source"] = "cloud"
            else:
                data["site_limits"] = extras.site_limits

    def _extras_command(self) -> GatewayExtras:
        if not self.extras.signed_supported:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="command_needs_v1r")
        return self.extras

    def _apply_extras(self, **values: Any) -> None:
        """Show a command's result now, without waiting for the next read."""
        if self.data is not None:
            self.async_set_updated_data({**self.data, **values})

    async def async_set_site_limit(self, direction: str, kilowatts: float | None) -> dict[str, Any]:
        extras = self._extras_command()
        try:
            limits = await extras.async_set_site_limit(direction, kilowatts)
        except TedapiError as err:
            self._note_command("site_limit", err)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="gateway_command_failed",
                                     translation_placeholders={"error": str(err)}) from err
        self._note_command("site_limit")
        _LOGGER.warning("Site %s limit set to %s", direction,
                        "no limit" if kilowatts is None else f"{kilowatts} kW")
        if self._full is not None:
            # The next fast polls lay their readings over the last full read.
            self._full["site_limits"] = limits
        self._apply_extras(site_limits=limits)
        return limits

    async def async_delay_calibration(self, hours: int) -> dict[str, Any] | None:
        extras = self._extras_command()
        try:
            status = await extras.async_delay_calibration(hours)
        except NotSupportedError as err:
            self._note_command("delay_calibration", err)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_supported_by_firmware") from err
        except TedapiError as err:
            self._note_command("delay_calibration", err)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="gateway_command_failed",
                                     translation_placeholders={"error": str(err)}) from err
        self._note_command("delay_calibration")
        started = self.calibration.started
        now = dt_util.utcnow()
        self.calibration.postponed(now)
        self._fire_calibration(started, now, "postponed")
        self._store.async_delay_save(self._state_to_save, 1)
        waiting = self.calibration.waiting_since
        self._apply_extras(calibration_delay=status, calibration=self.calibration.attributes(),
                           calibration_waiting=waiting.isoformat() if waiting else None)
        return status

    async def async_calibration_done(self) -> None:
        """Mark calibration as done: the listed request's calibration ran
        before the integration could see it, so it doesn't wait any more."""
        if self.calibration.dismissed():
            self._store.async_delay_save(self._state_to_save, 1)
            self._apply_extras(calibration_waiting=None)

    @callback
    def _fire_calibration(self, started: datetime | None, now: datetime, end: str | None = None) -> None:
        """The calibration event, when Battery calibrating changed: started
        is when the calibration began, as it was before the change."""
        after = self.calibration.started
        if (started is None) == (after is None):
            return
        if after is not None:
            _LOGGER.info("Battery calibration started")
            data: dict[str, Any] = {"phase": "started", "start": after.isoformat(), "end": None,
                                    "duration_seconds": None}
        elif started is not None:
            # Its own end (an end alert, or the alert went) is from this reading.
            how = end or (self.calibration.last_end if self.calibration.last_ended == now else "no_sign")
            _LOGGER.info("Battery calibration ended (%s)", how)
            data = {"phase": "ended", "start": started.isoformat(), "end": how,
                    "duration_seconds": round((now - started).total_seconds())}
        else:
            return
        self.hass.bus.async_fire(EVENT_CALIBRATION, {"config_entry_id": self.config_entry.entry_id, **data})

    async def async_remove_key(self, fingerprint: str) -> dict[str, Any] | None:
        extras = self._extras_command()
        try:
            keys = await extras.async_remove_key(fingerprint)
        except ValueError as err:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="key_not_removed",
                                         translation_placeholders={"error": str(err)}) from err
        except TedapiError as err:
            self._note_command("remove_key", err)
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="gateway_command_failed",
                                     translation_placeholders={"error": str(err)}) from err
        self._note_command("remove_key")
        self._apply_extras(registered_keys=keys)
        return keys

    async def _async_cloud_live(self, data: dict[str, Any]) -> None:
        """The site's live status from the cloud, when something needs it:
        a Wall Connector (the gateway doesn't report them), or the cloud
        readings option while the gateway can't be reached."""
        down = not data.get("local_ok")
        stand_in = down and (self.cloud_readings or self.cloud_only)
        data["wall_connectors"] = {}
        if not self.backends or not ((data.get("cloud_extras") or {}).get("wall_connectors") or stand_in):
            return
        live, read_at, grid = await self.hass.async_add_executor_job(self._cloud_live, stand_in)
        data["wall_connectors"] = wall_connectors(live)
        if grid is not None:
            # Keep the gateway's grid_status for outage tracking and controls.
            data["cloud_grid_status"], data["cloud_grid_updated"] = grid
            # Tesla's word for it: an outage or "Go off-grid" (the gateway
            # doesn't say which).
            data["island_status"] = island_status(live)
        if stand_in:
            readings = live_readings(live)
            if readings and self.cloud_only and "battery_full_kwh" not in readings:
                # No capacity figures from Tesla for this site: the rated
                # capacity stands in, with the level for the rest.
                estimate = nameplate_readings(readings, (data.get("cloud_extras") or {}).get("nameplate_energy_wh"))
                if estimate:
                    readings.update(estimate)
                    data["capacity_source"] = "nameplate"
            if readings:
                data.update(readings)
                data["readings_source"] = "cloud"
                # The Owner API's is read only every few minutes: say how old.
                data["readings_updated"] = live_time(live, read_at or dt_util.utcnow()).isoformat()
                if self.cloud_only:
                    # Tesla's own estimate, where it gives one: it knows the
                    # usable energy, which the live status may not carry.
                    hours = await self.hass.async_add_executor_job(self._cloud_backup_time)
                    if hours is not None:
                        data["backup_hours"], data["backup_hours_source"] = hours, "tesla"

    def _cloud_live(
        self, need_grid: bool,
    ) -> tuple[dict[str, Any], datetime | None, tuple[str, str] | None]:
        """Read the first live status and, if requested, the first fresh grid state.

        Existing live readings use the first backend that returns data.
        Only the grid entities look further if that response lacks a usable state,
        and less often while the next one has none either.
        """
        live: dict[str, Any] = {}
        read_at = None
        for backend in self.backends:
            if backend.failing:
                continue
            now = time.monotonic()
            seconds = backend.live_seconds
            # Read only for the grid state, and its last sample had none.
            keep = max(seconds, CLOUD_GRID_RETRY_SECONDS) if live and backend.live_no_grid else seconds
            if backend.live is not None and now - backend.live[0] < keep:
                values = backend.live[1]
            else:
                try:
                    values = backend.get_client().get_live() or {}
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("%s live status read failed: %s", backend.label, err)
                    values = {}
                backend.live, backend.live_at = (now, values), dt_util.utcnow()
            if not values:
                backend.live_no_grid = True
                continue
            if not live:
                live, read_at = values, backend.live_at
            if not need_grid:
                break
            # Allow one minute for reporting delay in addition to the poll cadence.
            checked_at = dt_util.utcnow()
            grid = live_grid_status(values, backend.live_at or checked_at, checked_at, timedelta(seconds=seconds + 60))
            backend.live_no_grid = grid is None
            if grid is not None:
                return live, read_at, grid
        return live, read_at, None

    def _cloud_backup_time(self) -> float | None:
        """Tesla's own backup time estimate (hours) from the first backup (in
        order) that gives one, read at most every CLOUD_BACKUP_TIME_SECONDS;
        None when none does."""
        for backend in self.backends:
            if backend.failing:
                continue
            now = time.monotonic()
            if backend.backup_time is None or now - backend.backup_time[0] >= CLOUD_BACKUP_TIME_SECONDS:
                hours = None
                try:
                    hours = backend.get_client().get_backup_time()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("%s backup time read failed: %s", backend.label, err)
                backend.backup_time = (now, hours)
            if backend.backup_time[1] is not None:
                return backend.backup_time[1]
        return None

    async def _async_cloud_outages(self, data: dict[str, Any]) -> None:
        """Without the gateway's readings (cloud only, no relay): the grid
        outages from Tesla's backup history. The last answer stays while the
        cloud doesn't give one."""
        if self.gateway_readings or not self.backends:
            return
        history = await self.hass.async_add_executor_job(self._cloud_backup_history)
        if history is not None:
            self._cloud_outages = history
        outages = outage_history(self._cloud_outages, dt_util.utcnow())
        if outages is not None:
            data["outages"] = outages

    def _cloud_backup_history(self) -> dict[str, Any] | None:
        """Tesla's backup history from the first backup (in order) that gives
        it, read at most every CLOUD_OUTAGES_SECONDS; None when none does."""
        for backend in self.backends:
            if backend.failing:
                continue
            now = time.monotonic()
            if backend.outages is None or now - backend.outages[0] >= CLOUD_OUTAGES_SECONDS:
                history = None
                try:
                    history = backend.get_client().get_backup_history()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("%s backup history read failed: %s", backend.label, err)
                backend.outages = (now, history if isinstance((history or {}).get("events"), list) else None)
            if backend.outages[1] is not None:
                return backend.outages[1]
        return None

    async def _async_cloud_vpp(self, data: dict[str, Any]) -> None:
        """Tesla's VPP programs answer: whether an event is running, and the
        current or next one (vpp.vpp_status). The last answer stays while the
        cloud doesn't give one."""
        if not self.backends:
            return
        due, self._vpp_read_due = self._vpp_read_due, False
        answer = await self.hass.async_add_executor_job(self._cloud_programs, due)
        if answer is not None:
            self._vpp_answer = answer
        status = vpp_status(self._vpp_answer, dt_util.utcnow())
        if status and status["event_active"] and status["event"] is None and self._vpp:
            # Tesla drops the event from its answer a few minutes before it
            # stops reporting it active (#62): the running one stays shown.
            status = {**status, "event": self._vpp.get("event")}
        if status != self._vpp:
            event = (status or {}).get("event") or {}
            _LOGGER.debug("VPP programs: %s, event_dispatch_state %s, event %s to %s, hold from %s",
                          "a program" if status else "no program", (status or {}).get("dispatch_state"),
                          event.get("start"), event.get("end"), event.get("hold_start"))
        self._vpp = status
        data["vpp"] = status
        self._follow_vpp_edge(status, due)

    def _follow_vpp_edge(self, status: dict[str, Any] | None, read: bool) -> None:
        """Read the programs answer again right after the start and the end
        of an event Tesla lists ahead, on top of the regular reads:
        VPP_EDGE_SECONDS after it and, while Tesla still reports the state
        from before, after each of VPP_EDGE_RETRY_SECONDS. read: this poll
        read for it. The sensors keep following what Tesla reports."""
        now = dt_util.utcnow()
        edge = self._vpp_edge
        if edge is not None and edge[0] <= now:
            if not read:
                return  # its read is on its way
            retries = VPP_EDGE_RETRY_SECONDS[self._vpp_edge_reads:]
            self._vpp_edge_reads += 1
            if retries and (status or {}).get("event_active") is not edge[1]:
                self._vpp_read_at(now + timedelta(seconds=retries[0]))
                return
            self._vpp_edge = edge = None
        ahead = vpp_edge(status, now)
        if ahead != edge:
            self.async_cancel_vpp_read()
            self._vpp_edge, self._vpp_edge_reads = ahead, 0
            if ahead is not None:
                self._vpp_read_at(ahead[0] + timedelta(seconds=VPP_EDGE_SECONDS))

    def _vpp_read_at(self, when: datetime) -> None:
        _LOGGER.debug("VPP programs: reading again at %s", when)
        self._vpp_edge_unsub = async_track_point_in_utc_time(self.hass, self._async_vpp_read, when)

    async def _async_vpp_read(self, _now: datetime) -> None:
        self._vpp_edge_unsub = None
        self._vpp_read_due = True
        await self.async_request_refresh()

    @callback
    def async_cancel_vpp_read(self) -> None:
        if self._vpp_edge_unsub is not None:
            self._vpp_edge_unsub()
            self._vpp_edge_unsub = None

    def _cloud_programs(self, due: bool = False) -> dict[str, Any] | None:
        """Tesla's VPP programs answer from the first backup (in order) that
        gives one, read at most every VPP_SECONDS, and every
        VPP_ENROLLED_SECONDS while it lists a program for the site, and now
        when due (_follow_vpp_edge); None when none does. A backup without
        the endpoint (HTTP 404) isn't asked again."""
        seconds = VPP_ENROLLED_SECONDS if self._vpp else VPP_SECONDS
        for backend in self.backends:
            if backend.failing or backend.vpp_unsupported:
                continue
            now = time.monotonic()
            if backend.vpp is None or due or now - backend.vpp[0] >= seconds:
                answer = None
                try:
                    answer = backend.get_client().get_programs()
                except Exception as err:  # noqa: BLE001
                    backend.vpp_unsupported = getattr(err, "status", None) == 404
                    _LOGGER.debug("%s VPP programs read failed: %s", backend.label, scrub(err))
                backend.vpp = (now, answer if isinstance(answer, dict)
                               and isinstance(answer.get("programs"), list) else None)
            if backend.vpp[1] is not None:
                return backend.vpp[1]
        return None

    async def _async_cloud_app_figures(self, data: dict[str, Any]) -> None:
        """The Tesla app's own day figures (Self-Powered, Energy Value) from
        the cloud backup. The last ones stay while the cloud doesn't give
        any; nothing is read while every sensor made from them is disabled."""
        if not self.backends:
            return
        registry = er.async_get(self.hass)
        din = self.din or self.config_entry.entry_id
        made = {key: entity for key in APP_FIGURES
                if (entity := registry.async_get(registry.async_get_entity_id("sensor", DOMAIN, f"{din}_{key}") or ""))}
        # Before the sensors are made, and while one of them is enabled.
        if not made or any(not entity.disabled for entity in made.values()):
            awaited = frozenset(key for key in YESTERDAY_FIGURES if key in made and not made[key].disabled)
            figures = await self.hass.async_add_executor_job(self._cloud_app_figures, awaited)
            if figures is not None:
                self._app_figures = figures
        data["app_figures"] = self._app_figures

    async def _async_cloud_charging(self, data: dict[str, Any]) -> None:
        """What the site's Wall Connectors charged today, from the cloud
        backup's charge history: only for a site with a Wall Connector, and
        not while the sensor made from it is disabled. The last answer stays
        while the cloud gives none."""
        if self.backends and data.get("wall_connectors"):
            registry = er.async_get(self.hass)
            unique_id = f"{self.din or self.config_entry.entry_id}_wall_connector_energy_today"
            made = registry.async_get(registry.async_get_entity_id("sensor", DOMAIN, unique_id) or "")
            if made is None or not made.disabled:
                read = await self.hass.async_add_executor_job(self._cloud_charging)
                if read is not None:
                    self._charging = read
        data["wall_connector_charging"] = self._charging

    def _cloud_charging(self) -> dict[str, Any] | None:
        """Read at most every CLOUD_CHARGING_SECONDS, from the first backup
        that has the charge history; one that answers HTTP 404 isn't asked
        again."""
        for backend in self.backends:
            if backend.failing or backend.charging_unsupported:
                continue
            now = time.monotonic()
            if backend.charging is None or now - backend.charging[0] >= CLOUD_CHARGING_SECONDS:
                read = (backend.charging or (now, None))[1]
                try:
                    read = backend.get_client().get_charging() or read
                except Exception as err:  # noqa: BLE001
                    if getattr(err, "status", None) == 404:
                        backend.charging_unsupported = True
                    _LOGGER.debug("%s charge history read failed: %s", backend.label, scrub(err))
                backend.charging = (now, read)
            if backend.charging[1] is not None:
                return backend.charging[1]
        return None

    def _cloud_app_figures(self, awaited: frozenset[str] = frozenset()) -> dict[str, Any] | None:
        """Today's shares so far and yesterday's figures, read at most every
        CLOUD_APP_FIGURES_SECONDS (yesterday's every CLOUD_APP_YESTERDAY_SECONDS:
        Tesla revises a day's figures after it ends); None when no backup
        gives any. `awaited`: the sensors in use that show yesterday's figure;
        while Tesla has none for one of them, it's asked for at every read.
        The Owner API is asked first, whatever the
        backups' order: it gives the Tesla app's own figures, while Tesla
        Fleet's Energy Value lagged hours behind the app and had none for the
        day yet (December 2026). A figure one backup doesn't give comes from
        the next. A backup that has neither history kind isn't asked again."""
        found: dict[str, Any] | None = None
        for backend in sorted(self.backends, key=lambda backend: backend.name != BACKEND_OWNER):
            if backend.failing or len(backend.figures_unsupported) == len(APP_FIGURE_KINDS):
                continue
            now = time.monotonic()
            if backend.figures is None or now - backend.figures[0] >= CLOUD_APP_FIGURES_SECONDS:
                backend.figures = (now, self._read_app_figures(backend, (backend.figures or (now, None))[1], awaited))
            if backend.figures[1] is not None:
                found = backend.figures[1] if found is None else _with_missing_figures(found, backend.figures[1])
            if found is not None and _figures_complete(found):
                break
        return found

    def _read_app_figures(self, backend: CloudBackend, last: dict[str, Any] | None,
                          awaited: frozenset[str] = frozenset()) -> dict[str, Any] | None:
        # Today's Energy Value isn't shown (see YESTERDAY_FIGURES): its
        # shares only.
        today = self._app_figures_of(backend, None, ("self_consumption",))
        if today is None:
            return None
        before = today["day"] - timedelta(days=1)
        yesterday = (last or {}).get("yesterday")
        if yesterday is not None and yesterday["day"] != before:
            yesterday = None
        now = time.monotonic()
        if (yesterday is None or backend.figures_yesterday_at is None
                or now - backend.figures_yesterday_at >= CLOUD_APP_YESTERDAY_SECONDS):
            backend.figures_yesterday_at = now
            read = self._app_figures_of(backend, before, APP_FIGURE_KINDS)
            if read is not None and read["day"] == before:  # not an answer for another day
                yesterday = read
        elif any(APP_FIGURES[key] not in yesterday for key in awaited):
            # Tesla has no Energy Value for the day that ended until some time
            # after midnight (none at 00:01, 5.07 at 02:01, December 2026).
            read = self._app_figures_of(backend, before, ("savings",))
            if read is not None and read["day"] == before:
                yesterday = yesterday | read
        return {"today": today, "yesterday": yesterday, "backend": backend.name,
                "read_at": dt_util.utcnow().isoformat()}

    @staticmethod
    def _app_figures_of(backend: CloudBackend, day: date | None, kinds: tuple[str, ...]) -> dict[str, Any] | None:
        """One day's figures (today's without a day): what each of the
        history kinds gave for the same day. None when none gave any."""
        figures: dict[str, Any] = {}
        for kind in kinds:
            if kind in backend.figures_unsupported:
                continue
            try:
                client = backend.get_client()
                read = client.get_self_powered(day) if kind == "self_consumption" else client.get_energy_value(day)
            except Exception as err:  # noqa: BLE001
                if getattr(err, "status", None) == 404:
                    backend.figures_unsupported.add(kind)
                _LOGGER.debug("%s %s history read failed: %s", backend.label, kind, scrub(err))
                continue
            if read is not None and figures.setdefault("day", read["day"]) == read["day"]:
                figures |= read
        return figures or None

    async def _async_cloud_energy(self, data: dict[str, Any]) -> None:
        """Without the gateway's counters: the lifetime and today's energy
        from Tesla's cloud history, and in cloud only the flows too (a local
        connection attributes them from its own readings). The last totals
        stay while the cloud doesn't answer, as the counters' do."""
        if not self.cloud_energy:
            return
        history = await self.hass.async_add_executor_job(self._cloud_history)
        if history:
            day, today = history_day(history["day"]), history_totals(history["day"])
            if day is None:  # no entry yet today
                counters: dict[str, float] | None = dict(self.cloud_counters.last) or None
            else:
                finished = {d: (history_totals(h) if h is not None else None)
                            for d, h in history["finished"].items()}
                lifetime = history_totals(history["lifetime"]) if "lifetime" in history else None
                before = self.cloud_counters.as_dict()
                counters = self.cloud_counters.update(day, today, finished, lifetime)
                if self.cloud_counters.as_dict() != before:
                    self._store.async_delay_save(self._state_to_save, 1)
            if counters is not None:
                self._cloud_energy_last = {**energy_history(day, today, counters),
                                           "energy_updated": history["read_at"], "energy_backend": history["backend"]}
        last = self._cloud_energy_last
        if last is None:
            return
        data["energy"], data["energy_today"] = dict(last["energy"]), dict(last["energy_today"])
        data["energy_day"] = last["energy_day"] or dt_util.now().date()
        data["energy_source"] = "cloud"
        data["energy_updated"], data["energy_backend"] = last["energy_updated"], last["energy_backend"]
        if self.cloud_only:
            data["flows"] = dict(last["flows"])

    def _cloud_history(self) -> dict[str, Any] | None:
        """Today's energy history from the first backup (in order) that gives
        it, read at most every CLOUD_HISTORY_SECONDS, with what the counters
        need besides (CloudEnergy): the day history of each finished day
        missed, and the lifetime history to start them or fill a gap. None
        when no backup gives it."""
        for backend in self.backends:
            if backend.failing:
                continue
            now = time.monotonic()
            if backend.history is not None and now - backend.history[0] < CLOUD_HISTORY_SECONDS:
                read = backend.history[1]
            else:
                read = {}
                try:
                    client = backend.get_client()
                    read["day"] = client.get_energy_history("day")
                    read["finished"] = {}
                    day = history_day(read["day"])
                    if day is not None:
                        missed = self.cloud_counters.missed_days(day)
                        # Past CATCH_UP_DAYS only the last day seen is read: the
                        # lifetime history covers the rest.
                        for finished in missed if len(missed) <= CATCH_UP_DAYS else missed[:1]:
                            read["finished"][finished] = self._finished_day(backend, client, finished)
                        if self.cloud_counters.needs_lifetime(day, read["finished"]):
                            read["lifetime"] = client.get_energy_history("lifetime")
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("%s energy history read failed: %s", backend.label, err)
                backend.history = (now, read)
            if getattr(read.get("day"), "series", None):
                return {**read, "backend": backend.name, "read_at": dt_util.utcnow().isoformat()}
        return None

    @staticmethod
    def _finished_day(backend: CloudBackend, client: Any, day: date) -> Any:
        """The day history of a finished day; None when it can't be read."""
        try:
            return client.get_energy_history("day", day)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("%s energy history of %s read failed: %s", backend.label, day, err)
            return None

    def _track_flows(self, data: dict[str, Any]) -> None:
        """Energy flows from the gateway's power readings (never the cloud's
        readings; in cloud only the cloud's history gives them instead)."""
        if self.cloud_only:
            self.flows.pause()
            return
        if data.get("local_ok"):
            # The lifetime counters on full reads only: fast polls carry the
            # last full read's. The cloud's counters fill no gap: they aren't
            # read together with the readings.
            counters = (data.get("energy") if data.get("full_read", True)
                        and data.get("energy_source") != "cloud" else None)
            filled = self.flows.update(dt_util.utcnow(), data.get("solar_power"), data.get("battery_power"),
                                       data.get("grid_power"), data.get("home_power"), counters=counters)
            if filled > 0:
                _LOGGER.info("Energy flows: %.2f kWh filled in from the lifetime counters after a gap", filled)
        else:
            self.flows.pause()
        data["flows"] = self.flows.summary()
        data["own_use_kwh"] = round(self.flows.own_use, 3)

    def _track_wear(self, data: dict[str, Any]) -> None:
        """One capacity sample per full read: the system's full capacity per
        pack (every pack in the gateway's config, as Battery health counts)."""
        read = len(data.get("packs") or {})
        listed = data.get("pack_count")
        packs = listed if isinstance(listed, int) and not isinstance(listed, bool) and listed > read else read
        full = data.get("battery_full_kwh")
        if (data.get("local_ok") and data.get("full_read", True) and packs
                and isinstance(full, (int, float)) and not isinstance(full, bool)):
            self.capacity_trend.update(dt_util.now().date(), full / packs, packs)
        data["capacity_trend"] = self.capacity_trend.summary()
        self._track_capacity_drops(data)

    def _track_capacity_drops(self, data: dict[str, Any]) -> None:
        """A repair for a pack whose full capacity fell suddenly, until it is
        back. Full reads only, and not while the battery calibrates: its
        capacity is being measured then. Left in place on unload, so Ignore
        survives a reload; it goes with the config entry."""
        packs = data.get("packs") or {}
        if data.get("local_ok") and data.get("full_read", True) and packs and self.calibration.started is None:
            self.capacity_drops.update(dt_util.now(), {sn: pack.get("full_kwh") for sn, pack in packs.items()})
        dropped = self.capacity_drops.dropped()
        prefix = f"battery_capacity_drop_{self.config_entry.entry_id}_"
        for serial, drop in dropped.items():
            if (issue_id := prefix + serial) in self._drop_issues:
                continue
            name = (packs.get(serial) or {}).get("name") or self._pack_names.get(serial) or DEFAULT_MODEL
            _LOGGER.warning("%s: the full capacity of %s fell from %.2f to %.2f kWh", self._log_name, name,
                            drop["from"], drop["to"])
            self._drop_issues.add(issue_id)
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key="battery_capacity_drop",
                translation_placeholders={"name": name, "before": f"{drop['from']:.1f}", "after": f"{drop['to']:.1f}",
                                          "percent": str(round((1 - drop["to"] / drop["from"]) * 100))})
        for issue_id in [known for known in self._drop_issues if known.removeprefix(prefix) not in dropped]:
            _LOGGER.info("%s: a battery's full capacity is back", self._log_name)
            self._drop_issues.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    @callback
    def _sync_device(self) -> None:
        """Keep the device page's firmware version and model current. The
        entities only set them when they're created, so a firmware update
        would otherwise show the old version until Home Assistant restarts."""
        if not self.din:
            return
        registry = dr.async_get(self.hass)
        identifier = (DOMAIN, self.din)
        # Newer Home Assistant looks devices up per config entry; the
        # identifiers-only lookup stops working in 2027.8.
        if hasattr(registry, "async_get_device_by_identifier"):
            device = registry.async_get_device_by_identifier(identifier, self.config_entry.entry_id)
        else:  # older Home Assistant (2026.2 has no per-entry lookup)
            device = registry.async_get_device(identifiers={identifier})
        if device is None:
            return  # not created yet: the entities create it with these values
        changes: dict[str, Any] = {}
        version = split_version(self.firmware_version)[0]
        if version and device.sw_version != version:
            changes["sw_version"] = version
        if device.model != self.model:
            changes["model"] = self.model
        if changes:
            registry.async_update_device(device.id, **changes)

    def _track_outages(self, data: dict[str, Any]) -> None:
        """Only the gateway's own readings count: unreachable is not an outage.
        Nor is an off-grid run: one started here, or one asked for elsewhere
        (the gateway's alert for it, from a full read: a fast poll carries
        the last full read's alerts)."""
        now = dt_util.utcnow()
        if data.get("local_ok"):
            requested = data.get("full_read", True) and REQUESTED_ISLAND_ALERT in (data.get("alerts") or ())
            change = self.outages.update(data.get("grid_status"), now, self.intentional_off_grid() or requested)
            if change is not None and change.phase == "taken_back":
                _LOGGER.info("The Powerwall is off-grid because it was asked to be (not from here): "
                             "not counted as a grid outage")
            elif change is not None:
                if change.phase == "started":
                    _LOGGER.warning("Grid outage: the Powerwall reports the grid %s", data.get("grid_status"))
                else:
                    _LOGGER.warning("Grid back after an outage of %.0f minutes", (change.duration_seconds or 0) / 60)
                self.hass.bus.async_fire(EVENT_GRID_OUTAGE, {
                    "config_entry_id": self.config_entry.entry_id,
                    "phase": change.phase,
                    "start": change.start.isoformat(),
                    "duration_seconds": change.duration_seconds,
                })
        # Cloud only: Tesla's backup history has given them already.
        data.setdefault("outages", self.outages.summary(now))

    def _track_daily(self, data: dict[str, Any]) -> None:
        """Today's energy from the lifetime counters (gateway readings only;
        the cloud's history brings its own today figures)."""
        energy = data.get("energy") or {}
        now = dt_util.utcnow()
        if data.get("energy_source") == "cloud":
            data["battery_net"] = self.battery_net.summary()
            data["grid_check"] = self.grid_check.summary()
            return
        if data.get("local_ok") and energy:
            data["energy_today"] = self.daily.update(energy, now)
            if data.get("full_read", True):  # fast polls carry the last counters
                self.battery_net.update(now, energy.get("battery_energy_charged"),
                                        energy.get("battery_energy_discharged"))
            self.grid_check.update(self.daily.day, data.get("grid_power"), energy.get("grid_energy_imported"),
                                   energy.get("grid_energy_exported"), now,
                                   phases=phases_mod.grid_phases(data.get("phases")))
        else:
            data["energy_today"] = {}
        data["energy_day"] = self.daily.day
        data["battery_net"] = self.battery_net.summary()
        data["grid_check"] = self.grid_check.summary()

    def _track_firmware(self, data: dict[str, Any]) -> None:
        """Announce a firmware update, then check signed access on it."""
        if data.get("local_ok"):
            change = self.firmware.update(data.get("firmware_version"), dt_util.utcnow())
            if change is not None:
                previous, version = split_version(change.previous)[0], split_version(change.version)[0]
                _LOGGER.warning("Powerwall firmware updated from %s to %s", previous, version)
                self._commands_allowed("firmware updated, the next command checks again")
                self.hass.bus.async_fire(EVENT_FIRMWARE_UPDATED, {
                    "config_entry_id": self.config_entry.entry_id,
                    "previous_version": previous,
                    "version": version,
                    "build": split_version(change.version)[1],
                })
            if self._conn_mode == MODE_V1R and self.firmware.previous is not None:
                works = data.get("tedapi_mode") == "v1r"
                if self.firmware.note_signed(works):
                    self._sync_firmware_issue(works)
        data["firmware"] = self.firmware.attributes()

    def _follower_issue_id(self) -> str:
        return f"powerwall_follower_hidden_{self.config_entry.entry_id}"

    def _drop_follower_issue(self) -> None:
        issue_id = self._follower_issue_id()
        self._write_issues.discard(issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _suppress_follower_issue(self) -> bool:
        """Don't show the missing-follower repair. The option is on, or the
        entry is cloud-only: it never reads followers on the home network, so
        the repair would have no reading that clears it."""
        return bool(self.config_entry.options.get(CONF_HIDE_FOLLOWER_ISSUE, False)) or self.cloud_only

    def _sync_follower_issue(self, missing: list[str] | None) -> None:
        """A repair while a follower Powerwall 3 stays out of the readings for
        FOLLOWER_MISSING_POLLS polls (a Wi-Fi hiccup skips it once or twice).

        Not deleted on unload, so Ignore in Home Assistant survives a reload.
        Home Assistant keeps that dismissal across a restart on its own, because
        the repair is not persistent. None means this reading can't tell (the
        vitals read failed, or there is nothing that can be missing): the repair
        is left as it is. Removed when the followers are actually back, or when
        the option turns it off."""
        if self._suppress_follower_issue():
            self._drop_follower_issue()
            return
        issue_id = self._follower_issue_id()
        if missing is None:
            return
        if not missing:
            self._follower_missing = 0
            # Also after a reload, when this session has not raised it again:
            # the issue is still in the registry from before the unload.
            if ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id) is not None:
                _LOGGER.info("All Powerwall 3s are in the readings again")
                self._write_issues.discard(issue_id)
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        self._follower_missing += 1
        if self._follower_missing < FOLLOWER_MISSING_POLLS or issue_id in self._write_issues:
            return
        signed = self._conn_mode == MODE_V1R
        # A count, not the serials: logs end up in public issues.
        _LOGGER.warning("%d Powerwall 3(s) missing from the readings%s", len(missing),
                        "; on the signed connection followers are read over the Wi-Fi fallback only"
                        if signed else "")
        self._write_issues.add(issue_id)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="powerwall_follower_wifi" if signed and self._wifi_host
            else "powerwall_follower_hotspot" if signed and self.follower_host
            else "powerwall_follower_hidden" if signed else "powerwall_follower_missing",
            translation_placeholders={"count": str(len(missing)), "wifi_host": self.follower_host},
        )

    def _schedule_fallback_check(self) -> None:
        """Check the Wi-Fi fallback address in the background when due: every
        WIFI_FALLBACK_CHECK_SECONDS, never in the way of a poll."""
        if self._conn_mode != MODE_V1R or not self._wifi_host or self._wifi_host == self._host:
            return
        now = time.monotonic()
        if self._fallback_checking or (self._fallback_checked_at is not None
                                       and now - self._fallback_checked_at < WIFI_FALLBACK_CHECK_SECONDS):
            return
        self._fallback_checking = True
        self._fallback_checked_at = now
        self.config_entry.async_create_background_task(
            self.hass, self._async_check_fallback(), "tesla_tedapi Wi-Fi fallback check")

    async def _async_check_fallback(self) -> None:
        try:
            ok = await self.hass.async_add_executor_job(gateway.answers, self._wifi_host)
        finally:
            self._fallback_checking = False
        self._sync_fallback_issue(ok, time.monotonic())

    def _sync_fallback_issue(self, ok: bool, now: float) -> None:
        """A repair once the Wi-Fi fallback address hasn't answered for
        WIFI_FALLBACK_DOWN_SECONDS; removed when it answers again (or the
        address is cleared: the entry reloads and its repairs are cleared).

        Only for an address that has answered before: one that never has was
        most likely kept from setup without Home Assistant ever joining the
        Powerwall's Wi-Fi (2.8.1 and earlier filled it in), and isn't news."""
        issue_id = f"wifi_fallback_unreachable_{self.config_entry.entry_id}"
        self._fallback_ok = ok
        if ok:
            self._fallback_down_since = None
            if self._fallback_answered != self._wifi_host:
                self._fallback_answered = self._wifi_host
                self._store.async_delay_save(self._state_to_save, 10)
            if issue_id in self._write_issues:
                _LOGGER.info("%s: the Wi-Fi fallback address answers again", self._log_name)
                self._write_issues.discard(issue_id)
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        if self._fallback_down_since is None:
            self._fallback_down_since = now
        if (now - self._fallback_down_since < WIFI_FALLBACK_DOWN_SECONDS or issue_id in self._write_issues
                or self._fallback_answered != self._wifi_host):
            return
        _LOGGER.warning("%s: the Wi-Fi fallback address hasn't answered for over an hour", self._log_name)
        self._write_issues.add(issue_id)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="wifi_fallback_unreachable",
            translation_placeholders={"wifi_host": self._wifi_host},
        )

    def _sync_firmware_issue(self, works: bool) -> None:
        issue_id = f"firmware_signed_access_{self.config_entry.entry_id}"
        version = split_version(self.firmware.version)[0]
        if works:
            _LOGGER.info("Signed local access works on firmware %s", version)
            self._write_issues.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        _LOGGER.warning("Signed local access stopped working after the firmware update to %s", version)
        self._write_issues.add(issue_id)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="firmware_signed_access",
            translation_placeholders={"version": str(version),
                                      "previous": str(split_version(self.firmware.previous)[0])},
        )

    def _check_cloud_writes(self, data: dict[str, Any]) -> None:
        """Compare cloud changes with the readings once Tesla had time to
        apply them. Until they match, the cloud is read fresh each poll."""
        now = time.monotonic()
        for key, write in list(self.cloud_writes.items()):
            if now < write.check_at:
                continue
            actual = data.get(key)
            issue_id = f"cloud_write_{key}_{self.config_entry.entry_id}"
            if _same(key, actual, write.wanted):
                del self.cloud_writes[key]
                _LOGGER.info("%s: confirmed (%s)", write.what, write.backend)
                if issue_id in self._write_issues:
                    self._write_issues.discard(issue_id)
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            if now < write.give_up_at:
                for backend in self.backends:
                    backend.cache = None
                continue
            del self.cloud_writes[key]
            _LOGGER.warning("%s through %s, but the Powerwall reports %s", write.what, write.backend, actual)
            capped = (key == "reserve" and isinstance(actual, (int, float))
                      and float(actual) < float(write.wanted) and round(float(actual)) == CLOUD_RESERVE_CAP)
            self._write_issues.add(issue_id)
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="cloud_reserve_capped" if capped else "cloud_write_mismatch",
                translation_placeholders={"wanted": str(write.wanted), "actual": str(actual),
                                          "backend": write.backend},
            )

    @staticmethod
    def _cloud_check_due(backend: CloudBackend) -> bool:
        if backend.check_at is None:
            return True
        since_check = time.monotonic() - backend.check_at
        if 0 < backend.failures < CLOUD_AUTH_FAILURES:
            return since_check >= CLOUD_RETRY_SECONDS
        # Working, or its repair is up: hourly is enough.
        # Any successful read counts as a check.
        last_ok = backend.last_ok
        if last_ok and (dt_util.utcnow() - last_ok).total_seconds() < CLOUD_CHECK_SECONDS:
            return False
        return since_check >= CLOUD_CHECK_SECONDS

    # ------------------------------------------------------------------
    # Password / key problems -> reauth; cloud sign-in -> repair
    # ------------------------------------------------------------------

    def _classify_failure(self, key_refused: bool | None = None, login_required: bool = False) -> str:
        """Why the signed connection failed: password, key, network, or a
        gateway that answers the login but not the reads (stalled, busy).
        key_refused: whether the client saw the gateway refuse the key; None
        when there was no client to ask (it couldn't be made).
        login_required: the gateway answered a connection without the
        customer login with "log in first"."""
        if not self.customer_login:
            # No login to try. The gateway asking for one counts as a refused
            # password: entering it (reauthentication) turns the login on.
            return "password" if login_required else "key" if key_refused else "network"
        if not self._gw_pwd:
            return "password"
        try:
            if self._customer_pwd:
                gateway.login(self._host, self._customer_pwd, True)
            else:
                gateway.login(self._host, self._gw_pwd, self._full_login)
        except gateway.GatewayPasswordRejected:
            return "password"
        except gateway.GatewayUnreachable:
            return "network"
        return "stalled" if key_refused is False else "key"

    def _same_gateway(self, din: str) -> bool:
        """Whether the gateway that answered is this entry's (its DIN). An
        entry whose id isn't a DIN has nothing to compare with."""
        expected = self.config_entry.unique_id or ""
        return "--" not in expected or din.strip().upper() == expected.strip().upper()

    @callback
    def _sync_wrong_gateway(self, wrong: bool) -> None:
        """A repair while the address reaches another Powerwall; gone once
        this one answers there again."""
        if wrong == self._wrong_gateway:
            return
        self._wrong_gateway = wrong
        issue_id = f"wrong_gateway_{self.config_entry.entry_id}"
        if not wrong:
            _LOGGER.info("%s: its own gateway answers at the address again", self._log_name)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        _LOGGER.warning("%s: the gateway at its address is a different Powerwall; nothing is read from it "
                        "or sent to it", self._log_name)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.ERROR, translation_key="wrong_gateway",
            translation_placeholders={"name": self._log_name})

    def _readonly_wanted(self) -> bool:
        """Read over the Powerwall's Wi-Fi with its password: only while the
        gateway refuses the key, on a signed connection with an address on
        the Powerwall's Wi-Fi."""
        return (self._conn_mode == MODE_V1R and self._key_refused_now and bool(self._gw_pwd)
                and bool(self.follower_host))

    def _connection_path(self, data: dict[str, Any]) -> str:
        if not data.get("local_ok"):
            return PATH_CLOUD
        if data.get("relay"):
            return PATH_RELAY
        if data.get("readonly") or self._conn_mode != MODE_V1R:
            return PATH_WIFI_PASSWORD
        return PATH_WIFI_FALLBACK if data.get("lan_failed") else PATH_SIGNED

    async def _async_note_local_failure(self, key_refused: bool | None = None,
                                        login_required: bool = False) -> None:
        if self._conn_mode != MODE_V1R or self._reauth_started:
            return
        reason = await self.hass.async_add_executor_job(self._classify_failure, key_refused, login_required)
        self._key_refused_now = reason == "key"
        if reason == "password":
            self._password_refused += 1
        elif reason == "key":
            self._key_refused += 1
        if self._password_refused >= PASSWORD_REFUSED_POLLS or self._key_refused >= KEY_REFUSED_POLLS:
            key = self._password_refused < PASSWORD_REFUSED_POLLS
            _LOGGER.warning("The Powerwall keeps refusing the %s; asking to set up access again",
                            "key" if key else "password")
            self._reauth_started = True
            # Not ConfigEntryAuthFailed: that stops polling, and the cloud
            # backup (or the read-only Wi-Fi readings) should keep going.
            self.config_entry.async_start_reauth(
                self.hass, data={**self.config_entry.data, REAUTH_KEY_REFUSED: True} if key else None)

    def _cloud_issue_id(self, backend: CloudBackend) -> str:
        prefix = "cloud_login" if backend.name == BACKEND_OWNER else "fleet_backup"
        return f"{prefix}_{self.config_entry.entry_id}"

    @staticmethod
    def _cloud_issue_key(backend: CloudBackend) -> str | None:
        """The repair a backup needs: sign in again (Owner API or Fleet API),
        or sign in to the Fleet API with the energy_cmds scope."""
        if backend.failing:
            return "cloud_login" if backend.name == BACKEND_OWNER else "fleet_backup"
        if backend.ok and not backend.writable():
            return "fleet_read_only"
        return None

    def _sync_cloud_issue(self) -> None:
        """One repair per backup that needs one; replaced when the reason
        changes, removed when it is fixed."""
        for backend in self.backends:
            issue_id = self._cloud_issue_id(backend)
            key = self._cloud_issue_key(backend)
            if key == backend.issue:
                continue
            if backend.issue:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            if key:
                ir.async_create_issue(
                    self.hass, DOMAIN, issue_id,
                    is_fixable=True,
                    is_persistent=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=key,
                    data={"entry_id": self.config_entry.entry_id},
                )
            backend.issue = key

    # ------------------------------------------------------------------
    # Setup health
    # ------------------------------------------------------------------

    def _read_token_expiry(self) -> float | None:
        from .tesla_cloud import redact_token_file  # noqa: PLC0415

        info = redact_token_file(os.path.join(self._owners_authpath, AUTH_FILE))
        expiries = [e for e in info.get("expires_at") or [] if isinstance(e, (int, float))]
        return max(expiries) if expiries else None

    async def _async_health(self, data: dict[str, Any]) -> dict[str, Any]:
        checks: dict[str, bool] = {}
        if self._conn_mode == MODE_V1R:
            if self.customer_login:
                checks["password_set"] = bool(self._gw_pwd)
            checks["signed_connection"] = data.get("tedapi_mode") == "v1r" or not data.get("local_ok")
        if self.gateway_readings:
            checks["gateway_reachable"] = bool(data.get("local_ok"))
        if self.counters_supported:
            checks["energy_counters"] = any(v is not None for v in (data.get("energy") or {}).values()) \
                or not data.get("local_ok")
        token_expires = None
        if self.cloud_enabled:
            # Checked by a real read at least hourly, not just "no failures yet".
            # One working backup is enough; a failing one has its own repair.
            checks["cloud_backup"] = any(backend.ok and backend.writable() for backend in self.backends)
        if self.backend(BACKEND_OWNER):
            # Only an Owner API sign-in has a token file; a Fleet API sign-in
            # is kept in the entry.
            now = time.monotonic()
            if self._token_expiry is None or now - self._token_expiry[0] > 600:
                self._token_expiry = (now, await self.hass.async_add_executor_job(self._read_token_expiry))
            if self._token_expiry[1]:
                token_expires = dt_util.utc_from_timestamp(self._token_expiry[1]).isoformat()
        problems = [name for name, ok in checks.items() if not ok]
        last_oks = [backend.last_ok for backend in self.backends if backend.last_ok]
        return {
            "state": "degraded" if problems else "ok",
            "checks": checks,
            "problems": problems,
            "wifi_fallback": bool(self._wifi_host) if self._conn_mode == MODE_V1R else None,
            # None until checked (or without a fallback address).
            "wifi_fallback_reachable": self._fallback_ok if self._conn_mode == MODE_V1R and self._wifi_host
            else None,
            "cloud_linked": self.cloud_enabled,
            "cloud_backends": {
                backend.name: {
                    "ok": backend.ok,
                    "can_change_settings": backend.writable(),
                    "failures": backend.failures,
                    "last_ok": backend.last_ok.isoformat() if backend.last_ok else None,
                }
                for backend in self.backends
            },
            "cloud_token_expires": token_expires,
            "cloud_last_ok": max(last_oks).isoformat() if last_oks else None,
            "read_times": self.read_times.summary(time.monotonic()),
        }

    # ------------------------------------------------------------------
    # Alerts
    # ------------------------------------------------------------------

    def _process_alerts(self, data: dict[str, Any]) -> None:
        now = dt_util.utcnow()
        self.alert_changes = []
        self.alerts.note_grid(data.get("grid_status"), now)
        # Full reads only: a fast poll carries the last full read's alerts, and
        # counted as a reading it would end the hold of a missing calibration
        # alert (HELD_ALERTS) at the next fast poll.
        if data.get("local_ok") and data.get("alerts") is not None and data.get("full_read", True):
            read = (data.get("packs") or {}).values()
            packs = {p["name"]: list(p["alerts"]) for p in read if p.get("alerts")}
            # A pack missing from this reading (the vitals read failed, or a
            # follower Powerwall 3 is away) says nothing about its alerts:
            # keep them, so they aren't cleared and raised again with a new
            # start time. Only for packs still known (see name_packs).
            names_read = {p["name"] for p in read}
            known = set(self._pack_names.values())
            for alert, sources in self.alerts.sources.items():
                for source in sources:
                    if source != "gateway" and source not in names_read and source in known:
                        packs.setdefault(source, []).append(alert)
            first = not self.alerts.initialised
            self.alert_changes = self.alerts.update(data["alerts"], packs, now)
            for change in self.alert_changes:
                _LOGGER.info("Powerwall alert %s: %s (%s)", change.kind, change.name, change.description)
            dispatch = getattr(getattr(self.config_entry, "runtime_data", None), "dispatch", None)
            dispatching = bool(dispatch and dispatch.active)
            calibrating = self.calibration.started
            self.calibration.update(self.alerts.details(), now, first=first,
                                    forced=forced_discharge(data, dispatching),
                                    strong=strong_export(data, dispatching))
            self._fire_calibration(calibrating, now)
        # A reading without alert data (the gateway timing out) keeps the
        # last list for the Alerts sensor, which otherwise read unknown
        # until the next full read.
        if data.get("alerts") is not None:
            self._alerts_listed = list(data["alerts"])
        data["alerts_listed"] = self._alerts_listed
        active = list(self.alerts.since)
        data["alert_level"] = level(active, self.alerts.expected)
        data["alert_summary"] = summary(active, self.texts, self.alerts.expected)
        data["alert_details"] = self.alerts.details()
        data["calibration"] = self.calibration.attributes()
        waiting = self.calibration.waiting_since
        data["calibration_waiting"] = waiting.isoformat() if waiting else None
        data["alert_problems"] = self.alerts.problems(now, self.problem_after)
        self._sync_issues(data["alert_problems"])

    def _sync_issues(self, problems: list[str]) -> None:
        """One repair issue per lasting warning or fault; removed when it clears."""
        # Named after the config entry, not the gateway DIN: Home Assistant
        # lists repair ids in every diagnostics download, unredacted, and the
        # DIN contains the gateway's serial number (#29).
        entry_id = self.config_entry.entry_id
        if self.din and not self._din_issues_cleared:
            # Up to 2.8.0 they were named after the DIN. Home Assistant keeps
            # such a repair, inactive, after a restart, so it stayed in every
            # diagnostics download (#35): remove those of this gateway.
            registry = ir.async_get(self.hass)
            prefix = f"alert_{self.din}_"
            for domain, issue_id in list(registry.issues):
                if domain == DOMAIN and issue_id.startswith(prefix):
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._din_issues_cleared = True
        wanted = {f"alert_{entry_id}_{name}": name for name in problems}
        for issue_id, name in wanted.items():
            if issue_id in self._issues:
                continue
            severity, description = describe(name, self.texts)
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR if severity == SEVERITY_FAULT else ir.IssueSeverity.WARNING,
                translation_key="powerwall_alert",
                translation_placeholders={
                    "alert": name,
                    "description": description,
                    "since": self.alerts.since[name].isoformat(timespec="minutes"),
                    "minutes": str(int(problem_after(name, self.problem_after).total_seconds() // 60)),
                },
            )
        for issue_id in self._issues - wanted.keys():
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._issues = set(wanted)

    @callback
    def async_sync_signin_issue(self) -> None:
        """A Fleet API backup chosen without a sign-in here (set up through
        the Tesla Fleet integration before 2.6): ask for one."""
        issue_id = f"fleet_signin_{self.config_entry.entry_id}"
        if not self.fleet_signin_needed:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(self.hass, DOMAIN, issue_id, is_fixable=True, is_persistent=False,
                              severity=ir.IssueSeverity.WARNING, translation_key="fleet_signin",
                              data={"entry_id": self.config_entry.entry_id})

    def async_clear_issues(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, f"fleet_signin_{self.config_entry.entry_id}")
        ir.async_delete_issue(self.hass, DOMAIN, f"wrong_gateway_{self.config_entry.entry_id}")
        self._wrong_gateway = False
        # The missing-follower repair stays, so an Ignore survives a reload.
        # It goes when the followers are back, or with the config entry.
        keep = f"powerwall_follower_hidden_{self.config_entry.entry_id}"
        for issue_id in self._issues | self._write_issues:
            if issue_id == keep:
                continue
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._issues = set()
        self._write_issues = set()
        for backend in self.backends:
            if backend.issue:
                ir.async_delete_issue(self.hass, DOMAIN, self._cloud_issue_id(backend))
                backend.issue = None
