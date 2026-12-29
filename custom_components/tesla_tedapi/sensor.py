"""Sensors for the Tesla Powerwall TEDAPI integration."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
import functools
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfReactivePower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import phases
from .alerts import LEVELS
from .cloud import CLOUD_ENERGY_EXTRAS, ENERGY_KEYS, LIVE_READINGS, shown_grid_status
from .const import APP_FIGURES, CONNECTION_PATHS, DOMAIN, PATH_CLOUD, PATH_NONE, YESTERDAY_FIGURES
from .coordinator import ENERGY_COUNTERS, TedapiConfigEntry, TedapiCoordinator
from .daily import day_start
from .entity import (
    AddConfigEntryEntitiesCallback,
    TedapiCloudEntity,
    TedapiEntity,
    add_vpp_once,
    add_when_reported,
    unit_device,
)
from .firmware import split_version
from .flows import FLOWS
from .outages import month_start
from .tariff import current as tariff_now, normalize as tariff_normalize
from .wear import efficiency_basis, round_trip_efficiency

# Coordinator-based: no limit on parallel updates.
PARALLEL_UPDATES = 0

# Usable energy per pack in Tesla's spec (Powerwall 2/3 and the expansion pack).
NOMINAL_PACK_KWH = 13.5
# The warranty commonly quoted for a pack: 70 % of that after 10 years.
WARRANTY_SHARE = 0.7


@dataclass(frozen=True, kw_only=True)
class TedapiSensorEntityDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    last_reset_fn: Callable[[dict[str, Any]], datetime | None] | None = None
    always_available: bool = False


def _bind[T](fn: Callable[..., T], **bound: Any) -> Callable[[dict[str, Any]], T]:
    """fn with a loop's values bound to its keyword arguments: the default
    argument trick for lambdas made in a loop, in a form mypy can check."""
    return functools.partial(fn, **bound)


def _site_details(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("site_details") or {}


def _outages(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("outages") or {}


def _minutes(seconds: float | None) -> float | None:
    return round(seconds / 60, 1) if isinstance(seconds, (int, float)) else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _month_start(d: dict[str, Any]) -> datetime | None:
    month = _outages(d).get("month")
    return month_start(month) if month else None


def _pct(part: float | None, whole: float | None) -> float | None:
    if not isinstance(part, (int, float)) or not isinstance(whole, (int, float)) or whole <= 0:
        return None
    return round(part / whole * 100, 1)


def _health(d: dict[str, Any]) -> float | None:
    """Full energy against the rated 13.5 kWh per pack. A new pack reads
    above 100 %: Tesla builds in more capacity than it rates.

    The system total counts every pack, also those missing from the readings
    (a follower Powerwall 3 on the signed connection); dividing it by the
    packs that are read made health read about 160 %. While some are missing,
    it is divided by the number of packs in the gateway's config. Otherwise
    the packs' own full energy is used where they report it."""
    packs = list((d.get("packs") or {}).values())
    if not packs:
        return None
    total = d.get("battery_full_kwh")
    if _pack_total(d) > len(packs) and isinstance(total, (int, float)):
        return _pct(total, NOMINAL_PACK_KWH * _pack_total(d))
    full = [p["full_kwh"] for p in packs if isinstance(p.get("full_kwh"), (int, float))]
    if full:
        return _pct(sum(full), NOMINAL_PACK_KWH * len(full))
    return _pct(d.get("battery_full_kwh"), NOMINAL_PACK_KWH * len(packs))


def _pack_total(d: dict[str, Any]) -> int:
    """Packs in the system: the gateway's config count when it lists more
    than the readings have, else the packs read."""
    read = len(d.get("packs") or {})
    listed = d.get("pack_count")
    return listed if isinstance(listed, int) and not isinstance(listed, bool) and listed > read else read


def _health_attrs(d: dict[str, Any]) -> dict[str, Any]:
    packs = list((d.get("packs") or {}).values())
    discharged = [p["discharged_kwh"] for p in packs if p.get("discharged_kwh") is not None]
    return {
        "nominal_kwh_per_pack": NOMINAL_PACK_KWH,
        "packs": _pack_total(d),
        # Fewer than "packs" while a follower Powerwall 3 is missing from the
        # readings; lifetime_discharged_kwh then covers these only.
        "packs_read": len(packs),
        "warranty_kwh": round(NOMINAL_PACK_KWH * WARRANTY_SHARE * _pack_total(d), 2),
        "lifetime_discharged_kwh": round(sum(discharged), 1) if discharged else None,
    }


GRID_STATUSES = ("up", "down", "syncing")


def _grid_status(value: Any) -> str | None:
    status = str(value).lower() if value is not None else None
    return status if status in GRID_STATUSES else None


def _firmware(d: dict[str, Any]) -> tuple[str | None, str | None]:
    return split_version(d.get("firmware_version"))


def _capacity_basis(d: dict[str, Any]) -> dict[str, Any]:
    """basis: nameplate when the capacity figures are estimated from the
    rated capacity (cloud only, a site Tesla gives no figures for)."""
    return {"basis": "nameplate"} if d.get("capacity_source") == "nameplate" else {}


def _power(key: str) -> TedapiSensorEntityDescription:
    return TedapiSensorEntityDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_bind(lambda d, k: d.get(k), k=key),
    )


def _split_power(key: str, source: str, sign: int) -> TedapiSensorEntityDescription:
    """One direction of a signed power reading, never negative (0 when the
    power flows the other way)."""
    return TedapiSensorEntityDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_bind(lambda d, s: round(max(sign * d[s], 0.0), 1) if d.get(s) is not None else None, s=source),
    )


def _energy(key: str) -> TedapiSensorEntityDescription:
    return TedapiSensorEntityDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        value_fn=_bind(lambda d, k: (d.get("energy") or {}).get(k), k=key),
    )


def _today_start(d: dict[str, Any]) -> datetime | None:
    day = d.get("energy_day")
    return day_start(day) if day else None


def _energy_today(key: str) -> TedapiSensorEntityDescription:
    """Today's energy (reset at local midnight), like Tesla Fleet's daily sensors."""
    return TedapiSensorEntityDescription(
        key=f"{key}_today",
        translation_key=f"{key}_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        # The Energy dashboard gives the same daily totals.
        entity_registry_enabled_default=False,
        value_fn=_bind(lambda d, k: (d.get("energy_today") or {}).get(k), k=key),
        last_reset_fn=_today_start,
    )


def _flow(name: str) -> TedapiSensorEntityDescription:
    """Lifetime energy of one flow (solar to home, grid to battery, ...),
    attributed from the power readings (see flows.py)."""
    return TedapiSensorEntityDescription(
        key=f"flow_{name}",
        translation_key=f"flow_{name}",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=_bind(lambda d, n: (d.get("flows") or {}).get(n), n=name),
    )


def _trend(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("capacity_trend") or {}


def _efficiency(d: dict[str, Any]) -> float | None:
    energy = d.get("energy") or {}
    return round_trip_efficiency(energy.get("battery_energy_charged"), energy.get("battery_energy_discharged"))


def _efficiency_attrs(d: dict[str, Any]) -> dict[str, Any]:
    energy = d.get("energy") or {}
    return efficiency_basis(energy.get("battery_energy_charged"), energy.get("battery_energy_discharged"))


# Sensors the cloud backup's live status can stand in for while the gateway
# can't be reached (the cloud readings option): the readings themselves and
# the ones split from them.
CLOUD_READING_SENSORS = frozenset({
    *LIVE_READINGS, "grid_import_power", "grid_export_power", "battery_discharge_power", "battery_charge_power",
    "battery_energy_remaining", "battery_full_capacity", "backup_time_remaining", "grid_services_power",
    "generator_power"})


# Sensors made from the gateway's lifetime energy counters. The gateway gives
# those only with the customer login: a signed connection without it (#23)
# doesn't make them.
COUNTER_SENSORS = frozenset({
    *ENERGY_COUNTERS, *(f"{key}_today" for key in ENERGY_COUNTERS),
    "battery_energy_charged_net", "battery_energy_discharged_net", "grid_counter_check", "own_use_energy",
    "battery_round_trip_efficiency"})

# The sensors of an entry without a local connection (cloud only): what the
# cloud's live status gives, and the check of the cloud itself.
CLOUD_ONLY_SENSORS = CLOUD_READING_SENSORS | {"grid_status", "setup_health"}
# In cloud only, made once Tesla's live status has a value for them: for
# some sites it gives no capacity figures at all (and so no backup time);
# the firmware version comes from the site info, which not every site has.
CLOUD_CAPACITY_SENSORS = frozenset({"battery_energy_remaining", "battery_full_capacity", "backup_time_remaining",
                                    "firmware_version"})
# In cloud only, made once Tesla's backup history has answered: the outages
# then come from it instead of the gateway's grid status.
CLOUD_OUTAGE_SENSORS = frozenset({"last_grid_outage", "last_grid_outage_duration", "grid_outages_month",
                                  "grid_outage_time_month"})
# In cloud only, the site info's import and export limits, read-only.
CLOUD_SITE_SENSORS = frozenset({"site_import_limit", "site_export_limit"})

# Energy sensors the cloud's history fills in without the gateway's counters
# (coordinator.cloud_energy): the six lifetime counters and their today
# sensors (the local keys, so dashboards carry over), in cloud only the flows
# too, and the cloud's own: grid services and a generator, each made once
# Tesla reports energy for it.
CLOUD_COUNTER_SENSORS = frozenset({*ENERGY_KEYS, *(f"{key}_today" for key in ENERGY_KEYS)})
CLOUD_FLOW_SENSORS = frozenset(f"flow_{name}" for name in FLOWS)
CLOUD_EXTRA_SENSORS = frozenset({*CLOUD_ENERGY_EXTRAS, *(f"{key}_today" for key in CLOUD_ENERGY_EXTRAS)})
CLOUD_ENERGY_SENSORS = CLOUD_COUNTER_SENSORS | CLOUD_FLOW_SENSORS | CLOUD_EXTRA_SENSORS

SENSORS: tuple[TedapiSensorEntityDescription, ...] = (
    # Power: battery + = discharging; grid + = importing
    _power("solar_power"),
    _power("battery_power"),
    _power("grid_power"),
    _power("home_power"),
    # The same, split by direction
    _split_power("grid_import_power", "grid_power", 1),
    _split_power("grid_export_power", "grid_power", -1),
    _split_power("battery_discharge_power", "battery_power", 1),
    _split_power("battery_charge_power", "battery_power", -1),
    # Charge
    TedapiSensorEntityDescription(
        key="battery_level",
        translation_key="battery_level",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("battery_level"),
    ),
    TedapiSensorEntityDescription(
        key="battery_soe",
        translation_key="battery_soe",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("battery_soe"),
    ),
    # Grid
    TedapiSensorEntityDescription(
        key="grid_status",
        translation_key="grid_status",
        device_class=SensorDeviceClass.ENUM,
        options=list(GRID_STATUSES),
        # The gateway reports UP, DOWN or SYNCING; the states are translated.
        value_fn=lambda d: _grid_status(shown_grid_status(d)),
        # Where the status came from and when the gateway last gave one
        # (#58); from a cloud reading, also Tesla's own word for an off-grid
        # site: an outage (unintentional) or "Go off-grid".
        attrs_fn=lambda d: {"source": d.get("grid_status_source"), "read_at": d.get("grid_status_read_at"),
                            **({"island_status": d["island_status"]} if d.get("island_status") else {})},
    ),
    TedapiSensorEntityDescription(
        key="grid_frequency",
        translation_key="grid_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("grid_frequency"),
    ),
    TedapiSensorEntityDescription(
        key="grid_voltage",
        translation_key="grid_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("grid_voltage"),
    ),
    # Lifetime energy (gateway meters)
    _energy("grid_energy_imported"),
    _energy("grid_energy_exported"),
    _energy("battery_energy_charged"),
    _energy("battery_energy_discharged"),
    # The battery counters netted in 5-minute windows, as Tesla's app counts
    # them (see battery_net.py).
    *(TedapiSensorEntityDescription(
        key=f"{key}_net",
        translation_key=f"{key}_net",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        value_fn=_bind(lambda d, k: (d.get("battery_net") or {}).get(k), k=key),
    ) for key in ("battery_energy_charged", "battery_energy_discharged")),
    _energy("solar_energy_produced"),
    _energy("home_energy_consumed"),
    # Today's grid counters against the grid power readings
    TedapiSensorEntityDescription(
        key="grid_counter_check",
        translation_key="grid_counter_check",
        device_class=SensorDeviceClass.ENUM,
        options=["ok", "mismatch", "collecting"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("grid_check") or {}).get("state"),
        attrs_fn=lambda d: {k: v for k, v in (d.get("grid_check") or {}).items() if k != "state"},
    ),
    # Today's energy
    _energy_today("grid_energy_imported"),
    _energy_today("grid_energy_exported"),
    _energy_today("battery_energy_charged"),
    _energy_today("battery_energy_discharged"),
    _energy_today("solar_energy_produced"),
    _energy_today("home_energy_consumed"),
    # Energy flows (attributed from the power readings)
    *(_flow(name) for name in FLOWS),
    # What the Powerwall used itself: the home counter less the flows into
    # the home (see flows.py). Derived, not measured.
    TedapiSensorEntityDescription(
        key="own_use_energy",
        translation_key="own_use_energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda d: d.get("own_use_kwh"),
    ),
    # Capacity
    TedapiSensorEntityDescription(
        key="battery_full_capacity",
        translation_key="battery_full_capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("battery_full_kwh"),
        # Each pack's capacity. Not its remaining energy, which changes on
        # every reading: that is on each pack's capacity sensor and in
        # Battery energy remaining. From the cloud without Tesla's figures:
        # the rated capacity (basis nameplate).
        attrs_fn=lambda d: {
            **{p["name"]: {"serial": sn, "full_kwh": p["full_kwh"]} for sn, p in (d.get("packs") or {}).items()},
            **_capacity_basis(d),
        },
    ),
    TedapiSensorEntityDescription(
        key="battery_energy_remaining",
        translation_key="battery_energy_remaining",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        # Includes the bottom 5 % the Tesla app hides, like Battery full
        # capacity (Predbat pairs the two); usable_kwh is the part above it.
        value_fn=lambda d: d.get("battery_remaining_kwh"),
        attrs_fn=lambda d: {"usable_kwh": d.get("battery_usable_kwh"), **_capacity_basis(d)},
    ),
    TedapiSensorEntityDescription(
        key="battery_health",
        translation_key="battery_health",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_health,
        attrs_fn=_health_attrs,
    ),
    # Battery economics
    TedapiSensorEntityDescription(
        key="battery_round_trip_efficiency",
        translation_key="battery_round_trip_efficiency",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        # Lifetime energy out of the battery over lifetime energy in.
        value_fn=_efficiency,
        attrs_fn=_efficiency_attrs,
    ),
    TedapiSensorEntityDescription(
        key="battery_capacity_fade",
        translation_key="battery_capacity_fade",
        native_unit_of_measurement=f"{PERCENTAGE}/y",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=2,
        # Of the rated capacity, per year: negative while the capacity falls.
        # Unknown until there are enough daily samples (see wear.py).
        value_fn=lambda d: _trend(d).get("pct_per_year"),
        attrs_fn=lambda d: {key: _trend(d).get(key) for key in ("kwh_per_year", "fit_kwh", "samples", "days")},
    ),
    TedapiSensorEntityDescription(
        key="battery_warranty_date",
        translation_key="battery_warranty_date",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        # When the capacity trend reaches the warranty level; unknown while
        # the trend is flat or rising, or there isn't enough history.
        value_fn=lambda d: _trend(d).get("warranty_date") if isinstance(_trend(d).get("warranty_date"), date) else None,
    ),
    TedapiSensorEntityDescription(
        key="backup_time_remaining",
        translation_key="backup_time_remaining",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda d: d.get("backup_hours"),
        # basis: tesla for Tesla's own estimate (cloud only).
        attrs_fn=lambda d: {"basis": "tesla"} if d.get("backup_hours_source") == "tesla" else {},
    ),
    # Diagnostics
    TedapiSensorEntityDescription(
        key="alerts",
        translation_key="alerts",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        # Number of alerts the gateway reports, including informational ones
        # such as SystemConnectedToGrid; the list is in the attributes.
        # A reading without alert data keeps the last list (alerts_listed).
        value_fn=lambda d: len(d["alerts_listed"]) if d.get("alerts_listed") is not None else None,
        attrs_fn=lambda d: {
            "alerts": d.get("alerts_listed") or [],
            "pack_alerts": {p["name"]: p["alerts"] for p in (d.get("packs") or {}).values()},
            # Each alert with severity, plain-language description and start time.
            "details": d.get("alert_details") or [],
        },
    ),
    TedapiSensorEntityDescription(
        key="alert_level",
        translation_key="alert_level",
        device_class=SensorDeviceClass.ENUM,
        options=list(LEVELS),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("alert_level"),
    ),
    TedapiSensorEntityDescription(
        key="active_alerts",
        translation_key="active_alerts",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("alert_summary"),
        attrs_fn=lambda d: {"details": d.get("alert_details") or []},
    ),
    TedapiSensorEntityDescription(
        key="gateway_started",
        translation_key="gateway_started",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("gateway_started"),
    ),
    TedapiSensorEntityDescription(
        key="firmware_version",
        translation_key="firmware_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        # The gateway reports "26.34.1 dcee474d": version, then build hash.
        value_fn=lambda d: _firmware(d)[0],
        attrs_fn=lambda d: {"build": _firmware(d)[1], **(d.get("firmware") or {})},
    ),
    TedapiSensorEntityDescription(
        key="setup_health",
        translation_key="setup_health",
        device_class=SensorDeviceClass.ENUM,
        options=["ok", "degraded"],
        entity_category=EntityCategory.DIAGNOSTIC,
        # Settings and cloud checks still mean something while the gateway is down.
        always_available=True,
        value_fn=lambda d: (d.get("health") or {}).get("state"),
        attrs_fn=lambda d: {k: v for k, v in (d.get("health") or {}).items() if k != "state"},
    ),
    TedapiSensorEntityDescription(
        key="connection",
        translation_key="connection",
        device_class=SensorDeviceClass.ENUM,
        options=["v1r", "wifi"],
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: "v1r" if d.get("tedapi_mode") == "v1r" else ("wifi" if d.get("tedapi_mode") else None),
    ),
    # Grid outages (kept while the gateway is unreachable; counts per month)
    TedapiSensorEntityDescription(
        key="last_grid_outage",
        translation_key="last_grid_outage",
        device_class=SensorDeviceClass.TIMESTAMP,
        always_available=True,
        value_fn=lambda d: _outages(d).get("last_start"),
        attrs_fn=lambda d: {"ended": _iso(_outages(d).get("last_end")), "ongoing": _outages(d).get("ongoing"),
                            **({"source": "cloud"} if _outages(d).get("source") == "cloud" else {})},
    ),
    TedapiSensorEntityDescription(
        key="last_grid_outage_duration",
        translation_key="last_grid_outage_duration",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        suggested_display_precision=0,
        always_available=True,
        value_fn=lambda d: _minutes(_outages(d).get("last_duration")),
    ),
    TedapiSensorEntityDescription(
        key="grid_outages_month",
        translation_key="grid_outages_month",
        state_class=SensorStateClass.TOTAL,
        always_available=True,
        value_fn=lambda d: _outages(d).get("month_count"),
        last_reset_fn=_month_start,
    ),
    TedapiSensorEntityDescription(
        key="grid_outage_time_month",
        translation_key="grid_outage_time_month",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=0,
        always_available=True,
        value_fn=lambda d: _minutes(_outages(d).get("month_seconds")),
        last_reset_fn=_month_start,
    ),
)


def _string(d: dict[str, Any], name: str) -> dict[str, Any]:
    return (d.get("strings") or {}).get(name) or {}


_LOGGER = logging.getLogger(__name__)

# An input is in use once it produces this much. An unused one reports a
# standing voltage and now and then 1 W of noise, and its voltage and state
# can move with the inverter (seen on a Powerwall 3 with nothing connected):
# sensors made on those signs were removed again at the next start, by
# _async_remove_unused_inputs, which goes by the power too.
IN_USE_WATTS = 20
STRING_KINDS = ("power", "voltage", "current", "state")


def _input_state(value: Any) -> str | None:
    """A solar input's state as the gateway names it, in lower case without
    the prefix ("Pv_Active_Parallel" -> "active_parallel"); None without one."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower().removeprefix("pv_")
    return text if text and text != "unknown" else None


def _input_in_use(values: dict[str, Any]) -> bool:
    return (values.get("power") or 0) >= IN_USE_WATTS


async def _async_remove_unused_inputs(hass: HomeAssistant, entry: TedapiConfigEntry, din: str) -> None:
    """Remove the solar input sensors of inputs that never produced: their
    power never reached IN_USE_WATTS in the recorder's statistics. They were
    created by older versions (or by noise) for inputs with nothing
    connected, e.g. with an external inverter, and showed as unavailable.
    Inputs without statistics are left alone."""
    registry = er.async_get(hass)
    prefix = f"{din}_string_"
    names = {e.unique_id[len(prefix):-len("_power")]: e.entity_id
             for e in er.async_entries_for_config_entry(registry, entry.entry_id)
             if e.domain == "sensor" and e.unique_id.startswith(prefix) and e.unique_id.endswith("_power")}
    if not names:
        return
    try:
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415
        from homeassistant.helpers.recorder import get_instance  # noqa: PLC0415

        stats = await get_instance(hass).async_add_executor_job(
            statistics_during_period, hass, datetime(2000, 1, 1, tzinfo=UTC), None,
            set(names.values()), "month", None, {"max"})
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Solar input cleanup skipped: %s", err)
        return
    for name, entity_id in names.items():
        rows = stats.get(entity_id) or []
        peaks = [peak for row in rows if isinstance(peak := row.get("max"), (int, float))]
        if not peaks or max(peaks) >= IN_USE_WATTS:
            continue
        _LOGGER.info("Solar input %s never produced (at most %s W): removing its sensors", name, max(peaks))
        for kind in STRING_KINDS:
            if eid := registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}{name}_{kind}"):
                registry.async_remove(eid)


def _string_sensors(name: str) -> list[TedapiSensorEntityDescription]:
    """Solar input (MPPT) `name` of the Powerwall 3's built-in inverter."""
    placeholders = {"string": name}
    return [
        TedapiSensorEntityDescription(
            key=f"string_{name}_power",
            translation_key="string_power",
            translation_placeholders=placeholders,
            native_unit_of_measurement=UnitOfPower.WATT,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            value_fn=_bind(lambda d, n: _string(d, n).get("power"), n=name),
            attrs_fn=_bind(lambda d, n: {"state": _string(d, n).get("state")}, n=name),
        ),
        TedapiSensorEntityDescription(
            key=f"string_{name}_voltage",
            translation_key="string_voltage",
            translation_placeholders=placeholders,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            device_class=SensorDeviceClass.VOLTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, n: _string(d, n).get("voltage"), n=name),
        ),
        TedapiSensorEntityDescription(
            key=f"string_{name}_current",
            translation_key="string_current",
            translation_placeholders=placeholders,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            device_class=SensorDeviceClass.CURRENT,
            state_class=SensorStateClass.MEASUREMENT,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, n: _string(d, n).get("current"), n=name),
        ),
        TedapiSensorEntityDescription(
            key=f"string_{name}_state",
            translation_key="string_state",
            translation_placeholders=placeholders,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, n: _input_state(_string(d, n).get("state")), n=name),
        ),
    ]


# Inverter temperatures: Powerwall 3 only. Added once the gateway reports
# them, so a Powerwall 2 doesn't get two sensors that stay unknown.
def _network(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("network") or {}


def _interface(d: dict[str, Any], name: str) -> dict[str, Any]:
    return (_network(d).get("interfaces") or {}).get(name) or {}


def _limit(d: dict[str, Any], key: str) -> Any:
    return (d.get("site_limits") or {}).get(key)


def _keys(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("registered_keys") or {}


def _programs(d: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return (d.get("load_programs") or {}).get(kind) or []


def _calibration(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("calibration_delay") or {}


def _signal_sensor(interface: str) -> TedapiSensorEntityDescription:
    return TedapiSensorEntityDescription(
        key=f"{interface}_signal",
        translation_key=f"{interface}_signal",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _interface(d, interface).get("signal"),
    )


def _limit_sensor(direction: str) -> TedapiSensorEntityDescription:
    key = f"{direction}_limit_kw"
    return TedapiSensorEntityDescription(
        key=f"site_{direction}_limit",
        translation_key=f"site_{direction}_limit",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        # No limit set: unknown, with limited false.
        value_fn=lambda d: _limit(d, key),
        attrs_fn=lambda d: {"limited": _limit(d, key) is not None},
    )


# The cloud's own energy (no gateway counter): grid services and a generator,
# lifetime and today, from Tesla's history (coordinator.cloud_energy).
CLOUD_EXTRA_ENERGY: tuple[TedapiSensorEntityDescription, ...] = tuple(
    description for key in CLOUD_ENERGY_EXTRAS for description in (_energy(key), _energy_today(key)))

# The cloud's own power readings (the gateway's meters don't have them),
# cloud only: grid services power once Tesla reports grid services for the
# site (enrolled or not: #62), generator power once Tesla has reported a
# generator producing.
CLOUD_LIVE_SENSORS: tuple[tuple[TedapiSensorEntityDescription, Callable[[dict[str, Any]], bool]], ...] = (
    (_power("grid_services_power"), lambda d: bool((d.get("cloud_extras") or {}).get("grid_services_reported"))),
    (replace(_power("generator_power"), entity_registry_enabled_default=False),
     lambda d: bool(d.get("generator_power")) or bool((d.get("energy") or {}).get("generator_energy_produced"))),
)


# Gateway features read through aiopytedapi (extras.py), each added once the
# gateway first reports it: (description, reported).
EXTRA_SENSORS: tuple[tuple[TedapiSensorEntityDescription, Callable[[dict[str, Any]], bool]], ...] = (
    (TedapiSensorEntityDescription(
        key="network_connection",
        translation_key="network_connection",
        device_class=SensorDeviceClass.ENUM,
        options=["wifi", "ethernet", "cellular", "none"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _network(d).get("active"),
        attrs_fn=lambda d: {"interfaces": _network(d).get("interfaces") or {}},
    ), lambda d: bool(_network(d))),
    (_signal_sensor("wifi"), lambda d: bool(_interface(d, "wifi"))),
    (_signal_sensor("cellular"), lambda d: bool(_interface(d, "cellular"))),
    (_limit_sensor("import"), lambda d: d.get("site_limits") is not None),
    (_limit_sensor("export"), lambda d: d.get("site_limits") is not None),
    (TedapiSensorEntityDescription(
        key="registered_keys",
        translation_key="registered_keys",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _keys(d).get("count"),
        attrs_fn=lambda d: {"states": _keys(d).get("states") or {}, "this_key": _keys(d).get("this_key"),
                            "keys": _keys(d).get("keys") or []},
    ), lambda d: bool(_keys(d))),
    (TedapiSensorEntityDescription(
        key="grid_code",
        translation_key="grid_code",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: _site_details(d).get("grid_code"),
        attrs_fn=lambda d: {key: _site_details(d).get(key) for key in ("country", "distributor", "utility")},
    ), lambda d: bool(_site_details(d).get("grid_code"))),
    # Sites with a Backup Switch or smart breakers: made once one has a program.
    (TedapiSensorEntityDescription(
        key="load_programs",
        translation_key="load_programs",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: len(_programs(d, "active")),
        attrs_fn=lambda d: {"active": _programs(d, "active"), "inactive": _programs(d, "inactive")},
    ), lambda d: bool(d.get("load_programs"))),
    # The home side of the gateway: the same as the grid's except in an outage.
    (TedapiSensorEntityDescription(
        key="home_frequency",
        translation_key="home_frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.get("home_frequency"),
    ), lambda d: d.get("home_frequency") is not None),
    (TedapiSensorEntityDescription(
        key="calibration_delays_left",
        translation_key="calibration_delays_left",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _calibration(d).get("calibration_delays_left"),
        attrs_fn=lambda d: {
            "max_calibration_delays": _calibration(d).get("max_calibration_delays"),
            "delay_remaining_seconds": _calibration(d).get("calibration_delay_remaining_seconds"),
        },
    ), lambda d: bool(_calibration(d))),
)


INVERTER_TEMPERATURES: tuple[TedapiSensorEntityDescription, ...] = (
    TedapiSensorEntityDescription(
        key="inverter_ambient_temperature",
        translation_key="inverter_ambient_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("inverter_ambient_temp"),
    ),
    TedapiSensorEntityDescription(
        key="inverter_heatsink_temperature",
        translation_key="inverter_heatsink_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("inverter_heatsink_temp"),
    ),
)


def _phases(d: dict[str, Any]) -> dict[str, Any]:
    return d.get("phases") or {}


def _phase_voltage_sensor(side: str, phase: str) -> TedapiSensorEntityDescription:
    """The voltage of one phase on the grid side ("grid") or the home side
    ("home") of the gateway. The home side is disabled by default: it reads
    the same as the grid side except during an outage."""
    return TedapiSensorEntityDescription(
        key=f"{side}_voltage_l{phase}",
        translation_key=f"phase_{side}_voltage",
        translation_placeholders={"phase": phase},
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=side == "grid",
        value_fn=_bind(lambda d, s, p: (_phases(d).get(f"{s}_voltage") or {}).get(p), s=side, p=phase),
    )


def _ct(d: dict[str, Any], meter: str, ct: str) -> dict[str, Any]:
    return ((_phases(d).get("meters") or {}).get(meter) or {}).get(ct) or {}


def _ct_key(meter: str, ct: str, kind: str) -> str:
    return f"meter_{meter.lower()}_ct_{ct.lower()}_{kind}"


def _ct_sensors(meter: str, ct: str) -> list[TedapiSensorEntityDescription]:
    """One current transformer of one of the gateway's meters: real power,
    current and reactive power (diagnostic, disabled by default)."""
    placeholders = {"meter": meter, "ct": ct}
    return [
        TedapiSensorEntityDescription(
            key=_ct_key(meter, ct, "power"),
            translation_key="meter_ct_power",
            translation_placeholders=placeholders,
            native_unit_of_measurement=UnitOfPower.WATT,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, m, c: _ct(d, m, c).get("power"), m=meter, c=ct),
        ),
        TedapiSensorEntityDescription(
            key=_ct_key(meter, ct, "current"),
            translation_key="meter_ct_current",
            translation_placeholders=placeholders,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            device_class=SensorDeviceClass.CURRENT,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, m, c: _ct(d, m, c).get("current"), m=meter, c=ct),
        ),
        TedapiSensorEntityDescription(
            key=_ct_key(meter, ct, "reactive_power"),
            translation_key="meter_ct_reactive_power",
            translation_placeholders=placeholders,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, m, c: _ct(d, m, c).get("reactive_power"), m=meter, c=ct),
        ),
    ]


def _fan(d: dict[str, Any], name: str) -> dict[str, Any]:
    return (d.get("fans") or {}).get(name) or {}


def _fan_sensor(name: str) -> TedapiSensorEntityDescription:
    """Inverter fan `name`: measured speed, with the drive duty (Powerwall 3)
    or target speed (Powerwall 2) in the attributes."""
    return TedapiSensorEntityDescription(
        key=f"fan_{name}_speed",
        translation_key="fan_speed",
        translation_placeholders={"fan": name},
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
        value_fn=_bind(lambda d, n: _fan(d, n).get("rpm"), n=name),
        attrs_fn=_bind(lambda d, n: {k: v for k, v in _fan(d, n).items() if k != "rpm"}, n=name),
    )


def _inverter_temp(d: dict[str, Any], inverter: str) -> dict[str, Any]:
    return (d.get("inverter_temps") or {}).get(inverter) or {}


def _inverter_temp_sensors(inverter: str) -> list[TedapiSensorEntityDescription]:
    """Ambient and heatsink temperature of a further Powerwall 3 inverter
    ("2", "3"), numbered like its fans. The leader's are INVERTER_TEMPERATURES."""
    return [
        TedapiSensorEntityDescription(
            key=f"inverter_{inverter}_{kind}_temperature",
            translation_key=f"inverter_n_{kind}_temperature",
            translation_placeholders={"inverter": inverter},
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_bind(lambda d, i, k: _inverter_temp(d, i).get(k), i=inverter, k=kind),
        )
        for kind in ("ambient", "heatsink")
    ]


def _pack(d: dict[str, Any], serial: str) -> dict[str, Any]:
    return (d.get("packs") or {}).get(serial) or {}


def _pack_attrs(d: dict[str, Any], serial: str) -> dict[str, Any]:
    """An expansion pack also names the Powerwall it is part of."""
    pack = _pack(d, serial)
    attrs = {"remaining_kwh": pack.get("remaining_kwh"), "part_number": pack.get("part_number"),
             "serial": serial, "role": pack.get("role")}
    if pack.get("powerwall"):
        attrs["powerwall"] = _pack(d, pack["powerwall"]).get("name")
    return attrs


READ_STATES: dict[Any, str] = {True: "read", False: "not_read"}


def _follower_sensor(serial: str, name: str) -> TedapiSensorEntityDescription:
    """Whether a follower Powerwall or its expansion pack is in the readings."""

    def unit(d: dict[str, Any]) -> dict[str, Any]:
        return (d.get("follower_units") or {}).get(serial) or {}

    return TedapiSensorEntityDescription(
        key=f"pack_{serial}_readings",
        translation_key="pack_readings",
        translation_placeholders={"pack": name},
        device_class=SensorDeviceClass.ENUM,
        options=list(READ_STATES.values()),
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: READ_STATES.get(unit(d).get("read")),
        attrs_fn=lambda d: {"role": unit(d).get("role"), "part_number": unit(d).get("part_number")},
    )


def _pack_wear_sensors(serial: str, name: str) -> list[TedapiSensorEntityDescription]:
    """Powerwall 3 battery counters; not on every model."""
    return [
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_discharged",
            translation_key="pack_discharged",
            translation_placeholders={"pack": name},
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_bind(lambda d, sn: _pack(d, sn).get("discharged_kwh"), sn=serial),
        ),
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_cycles",
            translation_key="pack_cycles",
            translation_placeholders={"pack": name},
            state_class=SensorStateClass.TOTAL_INCREASING,
            suggested_display_precision=0,
            entity_category=EntityCategory.DIAGNOSTIC,
            # Equivalent full cycles: lifetime discharge over the usable 13.5 kWh.
            value_fn=_bind(lambda d, sn: _cycles(_pack(d, sn).get("discharged_kwh")), sn=serial),
            attrs_fn=_bind(lambda d, sn: {
                "bms_full_cycles": _pack(d, sn).get("bms_cycles"),
                "over_discharges": _pack(d, sn).get("over_discharges"),
            }, sn=serial),
        ),
    ]


def _cycles(discharged: float | None) -> float | None:
    return round(discharged / NOMINAL_PACK_KWH, 1) if isinstance(discharged, (int, float)) else None


def _pack_sensors(serial: str, name: str) -> list[TedapiSensorEntityDescription]:
    return [
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_health",
            translation_key="pack_health",
            translation_placeholders={"pack": name},
            native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_bind(lambda d, sn: _pct(_pack(d, sn).get("full_kwh"), NOMINAL_PACK_KWH), sn=serial),
            attrs_fn=_bind(lambda d, sn: {
                "nominal_kwh": NOMINAL_PACK_KWH,
                "warranty_kwh": round(NOMINAL_PACK_KWH * WARRANTY_SHARE, 2),
            }, sn=serial),
        ),
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_capacity",
            translation_key="pack_capacity",
            translation_placeholders={"pack": name},
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY_STORAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_bind(lambda d, sn: _pack(d, sn).get("full_kwh"), sn=serial),
            attrs_fn=_bind(_pack_attrs, serial=serial),
        ),
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_temperature",
            translation_key="pack_temperature",
            translation_placeholders={"pack": name},
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            # Hottest cell reading; min and shunt in the attributes.
            value_fn=_bind(lambda d, sn: _pack(d, sn).get("temp_max"), sn=serial),
            attrs_fn=_bind(lambda d, sn: {
                "temp_min": _pack(d, sn).get("temp_min"),
                "shunt_temp": _pack(d, sn).get("shunt_temp"),
                "serial": sn,
            }, sn=serial),
        ),
    ]


def _pack_heatsink_sensor(serial: str, name: str) -> TedapiSensorEntityDescription:
    return TedapiSensorEntityDescription(
        key=f"pack_{serial}_heatsink_temperature",
        translation_key="pack_heatsink_temperature",
        translation_placeholders={"pack": name},
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_bind(lambda d, sn: _pack(d, sn).get("inverter_heatsink_temp"), sn=serial),
    )


def _pack_cell_temp_sensors(serial: str, name: str) -> list[TedapiSensorEntityDescription]:
    """Powerwall 2 cell temperature extremes from paired POD module vitals."""
    return [
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_{field}",
            translation_key=translation_key,
            translation_placeholders={"pack": name},
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            value_fn=_bind(lambda d, sn, f: _pack(d, sn).get(f), sn=serial, f=field),
        )
        for field, translation_key in (
            ("cell_temp_min", "pack_cell_temp_min"),
            ("cell_temp_max", "pack_cell_temp_max"),
        )
    ]


def _pack_electrical_sensors(serial: str, name: str) -> list[TedapiSensorEntityDescription]:
    """Individual Powerwall 2 electrical measurements."""
    power = (SensorDeviceClass.POWER, UnitOfPower.WATT)
    voltage = (SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT)
    fields = {
        "inverter_power": power,
        "inverter_charge_power": power,
        "inverter_discharge_power": power,
        "inverter_voltage_l1": voltage,
        "inverter_voltage_l2": voltage,
        "inverter_voltage": voltage,
        "inverter_frequency": (SensorDeviceClass.FREQUENCY, UnitOfFrequency.HERTZ),
        "inverter_nominal_power": power,
        "available_charge_power": power,
        "available_discharge_power": power,
        "power_limiter": (None, None),
    }
    return [
        TedapiSensorEntityDescription(
            key=f"pack_{serial}_{field}",
            translation_key=f"pack_{field}",
            translation_placeholders={"pack": name},
            device_class=device_class,
            native_unit_of_measurement=unit,
            state_class=SensorStateClass.MEASUREMENT if unit else None,
            entity_category=EntityCategory.DIAGNOSTIC,
            value_fn=_bind(lambda d, sn, f: _pack(d, sn).get(f), sn=serial, f=field),
        )
        for field, (device_class, unit) in fields.items()
    ]


def _unit_named(description: TedapiSensorEntityDescription) -> TedapiSensorEntityDescription:
    """The name of a per-unit sensor on its unit's device (#24): the device
    name says which Powerwall it is, so the entity name drops the pack name
    and the inverter number ("Powerwall 3 (2) Battery health", "Powerwall 3
    (2) Fan A speed" rather than "Powerwall 3 (2) health", "Fan 2A speed")."""
    key = description.translation_key or ""
    placeholders = dict(description.translation_placeholders or {})
    if key.startswith("pack_"):
        return replace(description, translation_key=f"unit_{key}", translation_placeholders=None)
    if key.startswith("inverter_n_"):
        return replace(description, translation_key=key.replace("inverter_n_", "inverter_"),
                       translation_placeholders=None)
    for name in ("string", "fan"):
        if name in placeholders:
            letter = str(placeholders[name]).lstrip("0123456789")
            if not letter:  # a Powerwall 2 inverter's only fan
                return replace(description, translation_key=f"unit_{key}", translation_placeholders=None)
            return replace(description, translation_placeholders={name: letter})
    return description


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TedapiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    # Without the gateway's counters, the cloud's history fills these in.
    from_cloud = CLOUD_COUNTER_SENSORS | (CLOUD_FLOW_SENSORS if coordinator.cloud_only else frozenset())
    if not coordinator.gateway_readings:
        made = CLOUD_ONLY_SENSORS - CLOUD_CAPACITY_SENSORS
        if coordinator.cloud_energy:
            made |= from_cloud
        async_add_entities(TedapiSensor(coordinator, d) for d in SENSORS if d.key in made)
    else:
        async_add_entities(TedapiSensor(coordinator, d) for d in SENSORS
                           if coordinator.counters_supported or d.key not in COUNTER_SENSORS
                           or (coordinator.cloud_energy and d.key in from_cloud))
        async_add_entities([ConnectionPathSensor(coordinator)])
        if coordinator.din:
            await _async_remove_unused_inputs(hass, entry, coordinator.din)
    registry = er.async_get(hass)

    # Solar inputs, inverter fans and battery packs come from the readings: add
    # them when they first appear (also after a start with the gateway
    # unreachable, or when an expansion pack is installed later).
    known: set[str] = set()

    def _registered(key: str) -> bool:
        return registry.async_get_entity_id("sensor", DOMAIN, f"{coordinator.din}_{key}") is not None

    # One device per Powerwall (#24): a fan, solar input or inverter
    # temperature added while its Powerwall's battery pack wasn't in the
    # readings yet (a follower read after the leader) goes on the gateway's
    # device. It waits here, by its unit_serials key, and moves to its
    # Powerwall's device as soon as that pack is read, without a reload.
    waiting: dict[str, list[TedapiSensor]] = {}

    async def _async_move(entities: list[TedapiSensor], serial: str) -> None:
        for entity in entities:
            if entity.hass is not None:  # a disabled entity was never added
                await entity.async_remove()
        async_add_entities(TedapiSensor(coordinator, _unit_named(entity.entity_description), serial)
                           for entity in entities)

    def _cloud_extra_energy() -> list[TedapiSensorEntityDescription]:
        """The cloud's own energy sensors (grid services, generator), each
        once Tesla's history has counted energy for it, or set up before."""
        data = coordinator.data or {}
        energy = data.get("energy") or {}
        if not coordinator.cloud_energy:
            return []
        found = []
        for description in CLOUD_EXTRA_ENERGY:
            base = description.key.removesuffix("_today")
            if description.key not in known and (energy.get(base) or _registered(description.key)):
                known.add(description.key)
                found.append(description)
        return found

    @callback
    def add_new() -> None:
        data = coordinator.data or {}
        if not coordinator.gateway_readings:
            # With a value now, or set up before (kept over a reading without one).
            capacity = [d for d in SENSORS if d.key in CLOUD_CAPACITY_SENSORS and d.key not in known
                        and (d.value_fn(data) is not None or _registered(d.key))]
            capacity += [d for d in SENSORS if d.key in CLOUD_OUTAGE_SENSORS and d.key not in known
                         and (_outages(data).get("source") == "cloud" or _registered(d.key))]
            site = [(d, reported) for d, reported in EXTRA_SENSORS if d.key in CLOUD_SITE_SENSORS]
            capacity += [d for d, reported in (*CLOUD_LIVE_SENSORS, *site)
                         if d.key not in known and (reported(data) or _registered(d.key))]
            known.update(d.key for d in capacity)
            async_add_entities(TedapiSensor(coordinator, d) for d in [*capacity, *_cloud_extra_energy()])
            return
        if extra := _cloud_extra_energy():
            async_add_entities(TedapiSensor(coordinator, d) for d in extra)
        if not data.get("local_ok"):
            return
        new: list[TedapiSensorEntityDescription] = []
        # Sensors of one Powerwall or Expansion Pack: on its own device with
        # one device per Powerwall on (#24), else with the others.
        units: dict[str, str] = {}
        later: dict[str, str] = {}  # description key -> unit_serials key
        serials = data.get("unit_serials") or {}
        for group in [group for group in waiting if unit_device(coordinator, serials.get(group))]:
            entry.async_create_task(hass, _async_move(waiting.pop(group), str(serials[group])))

        def of_unit(descriptions: list[TedapiSensorEntityDescription], serial: str | None,
                    group: str | None = None) -> list[TedapiSensorEntityDescription]:
            if unit_device(coordinator, serial) is None:
                if coordinator.unit_devices and group:
                    later.update({d.key: group for d in descriptions})
                return descriptions
            named = [_unit_named(d) for d in descriptions]
            units.update({d.key: str(serial) for d in named})
            return named
        for name, values in (data.get("strings") or {}).items():
            # In use now, or set up before (an input in use reads as standby
            # at night: keep providing its sensors after a restart then).
            registered = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{coordinator.din}_string_{name}_power") is not None
            if f"string_{name}" not in known and (_input_in_use(values) or registered):
                known.add(f"string_{name}")
                new += of_unit(_string_sensors(name), serials.get(f"string_{name}"), f"string_{name}")
        # Phases and current transformers in use now, or set up before (like
        # the solar inputs: a circuit that is idle now keeps its sensors).
        for side in ("grid", "home"):
            for phase, volts in (_phases(data).get(f"{side}_voltage") or {}).items():
                key = f"{side}_voltage_l{phase}"
                if key not in known and (phases.voltage_in_use(volts) or _registered(key)):
                    known.add(key)
                    new.append(_phase_voltage_sensor(side, phase))
        for meter, cts in (_phases(data).get("meters") or {}).items():
            for ct, values in cts.items():
                key = _ct_key(meter, ct, "power")
                if key not in known and (phases.ct_in_use(values) or _registered(key)):
                    known.add(key)
                    new += _ct_sensors(meter, ct)
        for description in INVERTER_TEMPERATURES:
            if description.key not in known and description.value_fn(data) is not None:
                known.add(description.key)
                new += of_unit([description], serials.get("inverter"), "inverter")
        for description, reported in EXTRA_SENSORS:
            if description.key not in known and reported(data):
                known.add(description.key)
                new.append(description)
        for inverter in data.get("inverter_temps") or {}:
            if f"inverter_{inverter}_temps" not in known:
                known.add(f"inverter_{inverter}_temps")
                group = f"inverter_{inverter}"
                new += of_unit(_inverter_temp_sensors(inverter), serials.get(group), group)
        for name in data.get("fans") or {}:
            if f"fan_{name}" not in known:
                known.add(f"fan_{name}")
                new += of_unit([_fan_sensor(name)], serials.get(f"fan_{name}"), f"fan_{name}")
        for serial, unit in (data.get("follower_units") or {}).items():
            if f"pack_{serial}_readings" not in known:
                known.add(f"pack_{serial}_readings")
                new += of_unit([_follower_sensor(serial, unit["name"])], serial)
        for serial, pack in (data.get("packs") or {}).items():
            if f"pack_{serial}" not in known:
                known.add(f"pack_{serial}")
                new += of_unit(_pack_sensors(serial, pack["name"]), serial)
            key = f"pack_{serial}_heatsink_temperature"
            if key not in known and (pack.get("inverter_heatsink_temp") is not None or _registered(key)):
                known.add(key)
                new += of_unit([_pack_heatsink_sensor(serial, pack["name"])], serial)
            for description in _pack_cell_temp_sensors(serial, pack["name"]):
                field = description.key.removeprefix(f"pack_{serial}_")
                if description.key not in known and (pack.get(field) is not None or _registered(description.key)):
                    known.add(description.key)
                    new += of_unit([description], serial)
            for description in _pack_electrical_sensors(serial, pack["name"]):
                field = description.key.removeprefix(f"pack_{serial}_")
                if description.key not in known and (pack.get(field) is not None or _registered(description.key)):
                    known.add(description.key)
                    new += of_unit([description], serial)
            if f"pack_{serial}_wear" not in known and pack.get("discharged_kwh") is not None:
                known.add(f"pack_{serial}_wear")
                new += of_unit(_pack_wear_sensors(serial, pack["name"]), serial)
        if new:
            entities = [TedapiSensor(coordinator, d, units.get(d.key)) for d in new]
            for entity in entities:
                if entity.entity_description.key in later:
                    waiting.setdefault(later[entity.entity_description.key], []).append(entity)
            async_add_entities(entities)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))

    if coordinator.tariff_enabled:
        async_add_entities([TeslaTariffSensor(coordinator), TariffPriceSensor(coordinator, "buy"),
                            TariffPriceSensor(coordinator, "sell")])

    if coordinator.cloud_enabled:
        add_when_reported(entry, coordinator, async_add_entities, [
            ("vpp_backup_reserve_reported",
             lambda: CloudValueSensor(coordinator, "vpp_backup_reserve", "vpp_backup_reserve")),
        ])
        add_vpp_once(entry, coordinator, lambda: async_add_entities([VppEventSensor(coordinator)]))
        # The Tesla app's own day figures: each added once the cloud backup
        # first gives it (a backup may have the shares and not the value).
        figures: set[str] = set()

        @callback
        def add_app_figures() -> None:
            read = (coordinator.data or {}).get("app_figures") or {}
            new = [key for key, field in APP_FIGURES.items() if key not in figures and (
                read.get("yesterday" if key in YESTERDAY_FIGURES else "today") or {}).get(field) is not None]
            figures.update(new)
            if new:
                async_add_entities([AppFigureSensor(coordinator, key) for key in new])

        add_app_figures()
        entry.async_on_unload(coordinator.async_add_listener(add_app_figures))
        # Wall Connectors come from the cloud backup's live status: added when
        # one first shows up, also while the gateway can't be reached.
        connectors: set[str] = set()

        @callback
        def add_wall_connectors() -> None:
            found = [din for din in (coordinator.data or {}).get("wall_connectors") or {} if din not in connectors]
            connectors.update(found)
            if found:
                async_add_entities(WallConnectorSensor(coordinator, din, description)
                                   for din in found for description in WALL_CONNECTOR_SENSORS)

        add_wall_connectors()
        entry.async_on_unload(coordinator.async_add_listener(add_wall_connectors))
        # What they charged today: added once Tesla's charge history answers.
        charging: list[WallConnectorEnergySensor] = []

        @callback
        def add_charging() -> None:
            if not charging and (coordinator.data or {}).get("wall_connector_charging"):
                charging.append(WallConnectorEnergySensor(coordinator))
                async_add_entities(charging)

        add_charging()
        entry.async_on_unload(coordinator.async_add_listener(add_charging))

    # The components of a Powerwall 3 that is the gateway: each added once
    # the gateway reports it.
    components: set[str] = set()

    @callback
    def add_components() -> None:
        read = (coordinator.data or {}).get("components") or {}
        found: list[SensorEntity] = []
        for component in COMPONENT_FIRMWARE:
            if component not in components and (read.get(component) or {}).get("firmware") is not None:
                components.add(component)
                found.append(ComponentFirmwareSensor(coordinator, component))
        for battery in read.get("batteries") or []:
            key = f"battery_{battery['number']}"
            if key not in components and battery.get("firmware") is not None:
                components.add(key)
                found.append(ComponentFirmwareSensor(coordinator, "battery", battery["number"]))
        if "connected" not in components and (read.get("connected") or {}).get("connected") is not None:
            components.add("connected")
            found.append(BatteriesConnectedSensor(coordinator))
        if found:
            async_add_entities(found)

    add_components()
    entry.async_on_unload(coordinator.async_add_listener(add_components))


class TedapiSensor(TedapiEntity, SensorEntity):
    entity_description: TedapiSensorEntityDescription

    # Attributes that change on (nearly) every reading while the state
    # doesn't, or that are only diagnostic detail: shown live, but kept out
    # of the recorder so they don't fill the database.
    _unrecorded_attributes = frozenset({
        # pack capacity / temperature
        "remaining_kwh", "temp_min", "shunt_temp", "part_number", "serial", "role", "powerwall",
        # grid counter check
        "counter_import_kwh", "counter_export_kwh", "power_import_kwh", "power_export_kwh",
        "import_difference_pct", "export_difference_pct", "covered_minutes", "gaps",
        "net_difference_kwh", "cross_phase_kwh",
        # setup health
        "checks", "cloud_backends", "cloud_token_expires", "cloud_last_ok", "wifi_fallback", "cloud_linked",
        "wifi_fallback_reachable", "read_times",
        # grid status (#58)
        "read_at",
        # round-trip efficiency: the counters behind it change on every poll
        "charged_kwh", "discharged_kwh", "min_charged_kwh",
        # battery energy remaining: changes with every reading
        "usable_kwh",
        # fans (drive duty, target speed)
        "duty", "target_rpm",
        # alert details (the alert codes themselves stay recorded)
        "details", "pack_alerts",
        # cloud readings: when the cloud's reading was taken
        "last_updated",
        # network status (signal per interface) and registered keys
        "interfaces", "keys",
    })

    def __init__(self, coordinator: TedapiCoordinator, description: TedapiSensorEntityDescription,
                 unit: str | None = None) -> None:
        super().__init__(coordinator, description.key, unit)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Unavailable while the gateway is unreachable, even though the
        coordinator keeps running on cloud data for the settings."""
        if self.entity_description.always_available:
            return super().available
        return super().available and (bool(self.data.get("local_ok", False)) or self._from_cloud)

    @property
    def _from_cloud(self) -> bool:
        """The gateway can't be reached and this reading comes from the cloud
        backup's live status instead (the cloud readings option), or this
        energy figure comes from the cloud's history (no gateway counters)."""
        key = self.entity_description.key
        if key == "grid_status":
            return self.data.get("cloud_grid_status") is not None
        if self._cloud_energy_key:
            return (self.data.get("energy_source") == "cloud"
                    and self.entity_description.value_fn(self.data) is not None)
        if key == "firmware_version":
            return self.data.get("firmware_source") == "cloud"
        if key in CLOUD_SITE_SENSORS:
            return self.data.get("site_limits_source") == "cloud"
        return (self.data.get("readings_source") == "cloud"
                and key in CLOUD_READING_SENSORS
                and self.entity_description.value_fn(self.data) is not None)

    @property
    def _cloud_energy_key(self) -> bool:
        """This sensor is one the cloud's history fills in: an energy
        counter, or in cloud only a flow (a local connection attributes the
        flows from its own readings)."""
        key = self.entity_description.key
        return key in CLOUD_ENERGY_SENSORS and (key not in CLOUD_FLOW_SENSORS or self.coordinator.cloud_only)

    @property
    def _cloud_updated_key(self) -> str:
        """The data key with the time the cloud took this value."""
        key = self.entity_description.key
        if key == "grid_status":
            return "cloud_grid_updated"
        if key == "firmware_version" or key in CLOUD_SITE_SENSORS:
            return "extras_updated"
        return "energy_updated" if self._cloud_energy_key else "readings_updated"

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.data)

    @property
    def last_reset(self) -> datetime | None:
        if self.entity_description.last_reset_fn and self.data:
            return self.entity_description.last_reset_fn(self.data)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attrs = self.entity_description.attrs_fn(self.data) if self.entity_description.attrs_fn and self.data else None
        if self._from_cloud:
            # Says so while the reading isn't the gateway's own.
            return {**(attrs or {}), "source": "cloud", "last_updated": self.data.get(self._cloud_updated_key)}
        return attrs


class CloudValueSensor(TedapiCloudEntity, SensorEntity):
    """A value only the Tesla cloud has: the backup reserve a VPP program
    keeps during its events (vpp_backup_reserve_percent)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: TedapiCoordinator, key: str, value_key: str) -> None:
        super().__init__(coordinator, key, value_key)
        self._attr_translation_key = key

    @property
    def native_value(self) -> Any:
        return self.extras.get(self._value_key)


class AppFigureSensor(TedapiEntity, SensorEntity):
    """One of the Tesla app's own day figures (Impact), from the cloud backup:
    the share of the home's energy today so far that came from solar, from
    the Powerwall or from both (Self-Powered, whole per cent, with
    `yesterday` the day before's), or yesterday's Energy Value: Tesla's
    estimate from the rate plan set in the app, not the bill (shown in Home
    Assistant's currency). `day` is the day the state is for."""

    def __init__(self, coordinator: TedapiCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._field = APP_FIGURES[key]
        self._day = "yesterday" if key in YESTERDAY_FIGURES else "today"
        if self._field == "value":
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_native_unit_of_measurement = coordinator.hass.config.currency
            self._attr_suggested_display_precision = 2
        else:
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_state_class = SensorStateClass.MEASUREMENT

    def _figures(self, day: str) -> dict[str, Any]:
        return (self.data.get("app_figures") or {}).get(day) or {}

    @property
    def available(self) -> bool:
        return super().available and self._figures(self._day).get(self._field) is not None

    @property
    def native_value(self) -> float | None:
        value: float | None = self._figures(self._day).get(self._field)
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        read = self.data.get("app_figures") or {}
        shown = self._figures(self._day)
        attrs: dict[str, Any] = {"day": shown["day"].isoformat() if shown else None}
        if self._day == "today":
            attrs["yesterday"] = self._figures("yesterday").get(self._field)
        attrs |= {"cloud_backend": read.get("backend"), "last_updated": read.get("read_at")}
        if self._field == "self_powered":
            attrs["grid"] = shown.get("grid")
        return attrs


# Components with one firmware sensor each (a battery has one per battery).
COMPONENT_FIRMWARE = ("inverter", "safety")


class ComponentFirmwareSensor(TedapiEntity, SensorEntity):
    """The firmware build (a git hash) of one component of the Powerwall 3
    that is the gateway: its inverter, its safety controller, or a battery
    (1 is its own, 2 and up the Expansion Packs). `state` is the component's
    own state, `connection` a battery's. Off by default: read every 5
    minutes while one of these or Firmware updating is enabled."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: TedapiCoordinator, component: str, number: int | None = None) -> None:
        super().__init__(coordinator, f"{component}_firmware" if number is None else f"battery_{number}_firmware")
        self._component, self._number = component, number
        self._attr_translation_key = f"{component}_firmware"
        if number is not None:
            self._attr_translation_placeholders = {"number": str(number)}

    @property
    def _values(self) -> dict[str, Any]:
        read = self.data.get("components") or {}
        if self._number is None:
            return read.get(self._component) or {}
        return next((battery for battery in read.get("batteries") or [] if battery["number"] == self._number), {})

    @property
    def available(self) -> bool:
        return (super().available and bool(self.data.get("local_ok"))
                and self._values.get("firmware") is not None)

    @property
    def native_value(self) -> str | None:
        value: str | None = self._values.get("firmware")
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {key: value for key, value in self._values.items() if key not in ("firmware", "number")}


class BatteriesConnectedSensor(TedapiEntity, SensorEntity):
    """How many batteries (its own and Expansion Packs) the Powerwall 3 that
    is the gateway has connected; `present` and `expected` are how many it
    finds and how many it was set up with, `state` the state of the group.
    Off by default, read with the component firmware."""

    _attr_translation_key = "batteries_connected"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "batteries_connected")

    @property
    def _values(self) -> dict[str, Any]:
        return (self.data.get("components") or {}).get("connected") or {}

    @property
    def available(self) -> bool:
        return (super().available and bool(self.data.get("local_ok"))
                and self._values.get("connected") is not None)

    @property
    def native_value(self) -> int | None:
        value: int | None = self._values.get("connected")
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {key: self._values.get(key) for key in ("present", "expected", "state")}


class VppEventSensor(TedapiEntity, SensorEntity):
    """When the current or next VPP event starts, from Tesla's VPP programs
    answer (#62); unknown when none is scheduled. hold_start is when Tesla
    started keeping the battery for it (it may hold it from the day before),
    end when the event is scheduled to end (Tesla may end it earlier: see
    VPP event active)."""

    _attr_translation_key = "vpp_event"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "vpp_event")

    @property
    def _event(self) -> dict[str, Any]:
        return (self.data.get("vpp") or {}).get("event") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("vpp"))

    @property
    def native_value(self) -> datetime | None:
        start: datetime | None = self._event.get("start")
        return start

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        event = self._event
        return {"end": _iso(event.get("end")), "hold_start": _iso(event.get("hold_start")),
                "opted_in": event.get("opted_in")}


class ConnectionPathSensor(TedapiEntity, SensorEntity):
    """How the latest reading reached Home Assistant: the signed connection,
    its Wi-Fi fallback address, the Wi-Fi password connection (also read-only
    while the gateway refuses the key), only the cloud backup, or nothing.
    Always available: it says why the other entities aren't. While the
    gateway can't be reached it shows when it last answered and the settings
    it last reported (those are kept out of the recorder)."""

    _attr_translation_key = "connection_path"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = CONNECTION_PATHS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({"last_known_settings"})

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "connection_path")

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> str | None:
        return self.coordinator.connection_path

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        coordinator = self.coordinator
        if coordinator.connection_path not in (PATH_CLOUD, PATH_NONE):
            return None  # the gateway answers: its entities show all of it
        return {"last_local_read": _iso(coordinator.last_local_read),
                "last_known_settings": coordinator.last_known_settings}


@dataclass(frozen=True, kw_only=True)
class WallConnectorSensorEntityDescription(SensorEntityDescription):
    value_key: str


WALL_CONNECTOR_SENSORS = (
    WallConnectorSensorEntityDescription(
        key="power",
        translation_key="wall_connector_power",
        value_key="power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Tesla's own state numbers, as the cloud reports them.
    WallConnectorSensorEntityDescription(
        key="state",
        translation_key="wall_connector_state",
        value_key="state",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    WallConnectorSensorEntityDescription(
        key="fault_state",
        translation_key="wall_connector_fault_state",
        value_key="fault_state",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    # The plugged-in vehicle's VIN, or "disconnected".
    WallConnectorSensorEntityDescription(
        key="vin",
        translation_key="wall_connector_vin",
        value_key="vin",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


class WallConnectorEnergySensor(TedapiEntity, SensorEntity):
    """What the site's Wall Connectors charged today, from the charge
    sessions in Tesla's charge history (the cloud backup): the sessions that
    started today in the site's time zone, all Wall Connectors together. It
    starts again from 0 each day."""

    _attr_translation_key = "wall_connector_energy_today"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "wall_connector_energy_today")

    @property
    def _charging(self) -> dict[str, Any]:
        return self.data.get("wall_connector_charging") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._charging)

    @property
    def native_value(self) -> float | None:
        value: float | None = self._charging.get("energy_kwh")
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        charging = self._charging
        day = charging.get("day")
        return {"day": day.isoformat() if day else None, "sessions": charging.get("sessions"),
                "last_session_start": charging.get("last_start"),
                "last_session_energy": charging.get("last_energy_kwh"),
                "last_session_seconds": charging.get("last_seconds")}


class WallConnectorSensor(TedapiEntity, SensorEntity):
    """A Wall Connector reading from the cloud backup's live status (the
    gateway doesn't report Wall Connectors). Named after the last characters
    of the Wall Connector's serial number."""

    entity_description: WallConnectorSensorEntityDescription

    def __init__(self, coordinator: TedapiCoordinator, din: str,
                 description: WallConnectorSensorEntityDescription) -> None:
        super().__init__(coordinator, f"wall_connector_{din}_{description.key}")
        self.entity_description = description
        self._din = din
        self._attr_translation_placeholders = {"connector": din[-4:]}

    @property
    def _reading(self) -> dict[str, Any]:
        return (self.data.get("wall_connectors") or {}).get(self._din) or {}

    @property
    def available(self) -> bool:
        return super().available and self._reading.get(self.entity_description.value_key) is not None

    @property
    def native_value(self) -> Any:
        return self._reading.get(self.entity_description.value_key)


class TariffPriceSensor(TedapiEntity, SensorEntity):
    """The Tesla tariff's price now, to buy ("buy") or for feed-in ("sell"),
    per kWh in Home Assistant's currency. Follows the tariff's periods."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: TedapiCoordinator, side: str) -> None:
        super().__init__(coordinator, f"tariff_{side}_price")
        self._side = side
        self._attr_translation_key = f"tariff_{side}_price"
        self._attr_native_unit_of_measurement = f"{coordinator.hass.config.currency}/{UnitOfEnergy.KILO_WATT_HOUR}"

    @property
    def _now(self) -> dict[str, Any]:
        return tariff_now(tariff_normalize(self.coordinator.tariff), dt_util.now())

    @property
    def available(self) -> bool:
        return self.coordinator.tariff is not None and self._now[f"{self._side}_rate"] is not None

    @property
    def native_value(self) -> float | None:
        rate: float | None = self._now[f"{self._side}_rate"]
        return rate

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = self._now
        prefix = "sell_" if self._side == "sell" else ""
        return {"season": now[f"{prefix}season"], "period": now[f"{prefix}period"]}


class TeslaTariffSensor(TedapiEntity, SensorEntity):
    """Tesla tariff (optional, cloud only): the name as state, the current
    period and rates as attributes, and the raw tariff kept out of the
    recorder."""

    _attr_translation_key = "tesla_tariff"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:cash-clock"
    _unrecorded_attributes = frozenset({"tariff"})

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "tesla_tariff")

    @property
    def available(self) -> bool:
        return self.coordinator.tariff is not None

    @property
    def native_value(self) -> str | None:
        norm = tariff_normalize(self.coordinator.tariff)
        return str(norm["name"])[:255] if norm and norm["name"] else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        tariff = self.coordinator.tariff
        norm = tariff_normalize(tariff)
        if norm is None:
            return None
        return {
            "utility": norm["utility"],
            **tariff_now(norm, dt_util.now()),
            "backend": self.coordinator.tariff_backend,
            "tariff": tariff,
        }
