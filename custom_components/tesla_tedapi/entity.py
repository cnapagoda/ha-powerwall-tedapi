"""Base entity for the Tesla Powerwall TEDAPI integration."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

try:
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
except ImportError:  # Home Assistant < 2025.2
    from homeassistant.helpers.entity_platform import (  # type: ignore[assignment]
        AddEntitiesCallback as AddConfigEntryEntitiesCallback,
    )

from .const import DOMAIN, DROPPABLE_SETTINGS
from .coordinator import PACK_NAMES, TedapiCoordinator, model_id
from .firmware import split_version

__all__ = ["AddConfigEntryEntitiesCallback", "TedapiCloudEntity", "TedapiControlEntity", "TedapiEntity",
           "add_when_reported", "unit_device", "unit_identifier"]


def unit_identifier(din: str, serial: str) -> str:
    """The device identifier of one Powerwall or Expansion Pack (#24). Stable:
    switching one device per Powerwall off and on again brings back the same
    devices."""
    return f"{din}_{serial}"


def gateway_link(coordinator: TedapiCoordinator, din: str) -> dict[str, Any]:
    """How a Powerwall's or Expansion Pack's device points at the gateway's.
    Newer Home Assistant takes the gateway device's id (the link by
    identifier stops working in 2027.8); older Home Assistant only knows the
    identifier."""
    fields = getattr(DeviceInfo, "__dataclass_fields__", None) or getattr(DeviceInfo, "__annotations__", {})
    registry = dr.async_get(coordinator.hass)
    if "via_device_id" not in fields or not hasattr(registry, "async_get_device_by_identifier"):
        return {"via_device": (DOMAIN, din)}
    entry_id = coordinator.config_entry.entry_id
    gateway = (registry.async_get_device_by_identifier((DOMAIN, din), entry_id)
               # Not there yet: its own entities fill in the rest.
               or registry.async_get_or_create(config_entry_id=entry_id, identifiers={(DOMAIN, din)}))
    return {"via_device_id": gateway.id}


def unit_device(coordinator: TedapiCoordinator, serial: str | None) -> DeviceInfo | None:
    """The device of the Powerwall or Expansion Pack with this serial number,
    linked to the gateway's; None with one device per Powerwall off, or for a
    unit that is neither among the battery packs read nor a follower in the
    gateway's config."""
    din = coordinator.din
    if not coordinator.unit_devices or not din or not serial:
        return None
    data = coordinator.data or {}
    pack = (data.get("packs") or {}).get(serial) or (data.get("follower_units") or {}).get(serial)
    if pack is None:
        return None
    part = str(pack.get("part_number") or "")
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, unit_identifier(din, serial))},
        "name": pack.get("name") or serial,
        "manufacturer": "Tesla",
        "model": PACK_NAMES.get(part.split("-", maxsplit=1)[0], "Battery"),
        "model_id": part or None,
        "serial_number": serial,
        **gateway_link(coordinator, din),
    }
    return DeviceInfo(**info)  # type: ignore[typeddict-item,no-any-return]


class TedapiEntity(CoordinatorEntity[TedapiCoordinator]):
    """One device per gateway (DIN); unique ids are "<DIN>_<key>". With one
    device per Powerwall on, an entity of one unit (`unit`: its serial
    number) is on that unit's device instead; its unique id stays."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: TedapiCoordinator, key: str, unit: str | None = None) -> None:
        super().__init__(coordinator)
        din = coordinator.din or coordinator.config_entry.entry_id
        self._attr_unique_id = f"{din}_{key}"
        if (device := unit_device(coordinator, unit)) is not None:
            self._attr_device_info = device
            return
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, din)},
            name="Powerwall TEDAPI",
            manufacturer="Tesla",
            # Kept current by the coordinator (firmware updates, packs).
            model=coordinator.model,
            model_id=model_id(coordinator.din),
            serial_number=din,
            sw_version=split_version(coordinator.firmware_version)[0],
        )

    @property
    def data(self) -> dict[str, Any]:
        return self.coordinator.data or {}


class TedapiControlEntity(TedapiEntity):
    """A Powerwall setting. Stays available while the gateway is down as long
    as the cloud still answers."""

    @property
    def available(self) -> bool:
        return super().available and self.data.get("control_source") is not None

    def __init__(self, coordinator: TedapiCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._setting_key = key

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Where the value came from (local, cloud or mixed) and which cloud
        backup answered, and for settings the Powerwall drops now and then,
        whether it is missing and how often it was restored (see the
        coordinator)."""
        attrs: dict[str, Any] = {"source": self.data.get("control_source"),
                                 "cloud_backend": self.data.get("control_backend")}
        key = self._setting_key
        if key in DROPPABLE_SETTINGS:
            attrs["missing_on_powerwall"] = bool(self.data.get(f"{key}_missing"))
            attrs["restored_count"] = self.data.get(f"{key}_restores", 0)
            last = self.data.get(f"{key}_last_restored")
            attrs["last_restored"] = last.isoformat() if last else None
        return attrs


class TedapiCloudEntity(TedapiEntity):
    """A setting or state that only the Tesla cloud has (Storm Watch and
    similar), read and changed through the cloud backup."""

    def __init__(self, coordinator: TedapiCoordinator, key: str, value_key: str) -> None:
        super().__init__(coordinator, key)
        self._value_key = value_key

    @property
    def extras(self) -> dict[str, Any]:
        return self.data.get("cloud_extras") or {}

    @property
    def available(self) -> bool:
        return super().available and self.extras.get(self._value_key) is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"cloud_backend": self.extras.get("backend")}


def add_when_reported(
    entry: ConfigEntry,
    coordinator: TedapiCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    candidates: list[tuple[str, Callable[[], Entity]]],
) -> None:
    """Add each (flag, factory) entity once the cloud backup reports the
    flag (e.g. the site is Storm Watch capable); sites without it never get
    the entity. Also catches a cloud backup that answers after setup."""
    known: set[str] = set()

    @callback
    def add_new() -> None:
        extras = (coordinator.data or {}).get("cloud_extras") or {}
        new = []
        for flag, factory in candidates:
            if flag not in known and extras.get(flag):
                known.add(flag)
                new.append(factory())
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


def add_vpp_once(entry: ConfigEntry, coordinator: TedapiCoordinator, add: Callable[[], None]) -> None:
    """Call add once Tesla's VPP programs answer lists a program for the site
    (#62); sites without one never get the VPP entities."""
    added = False

    @callback
    def add_new() -> None:
        nonlocal added
        if not added and (coordinator.data or {}).get("vpp"):
            added = True
            add()

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))
