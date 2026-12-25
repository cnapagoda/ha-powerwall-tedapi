"""Grid connection, alerts, dispatch sessions, backup events and cloud states."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback

from .alerts import describe
from .cloud import shown_grid_status
from .coordinator import TedapiConfigEntry, TedapiCoordinator
from .dispatch import DispatchSession
from .entity import (
    AddConfigEntryEntitiesCallback,
    TedapiCloudEntity,
    TedapiEntity,
    add_vpp_once,
    add_when_reported,
)
from .extras import SITE_HEALTH_KEYS
from .off_grid import OffGridSession

# Coordinator-based: no limit on parallel updates.
PARALLEL_UPDATES = 0
# The gateway's network interfaces, as the network status names them.
INTERNET_INTERFACES = ("wifi", "ethernet", "cellular")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TedapiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    entities: list[BinarySensorEntity] = [GridConnectedSensor(coordinator, entry.runtime_data.off_grid)]
    if coordinator.gateway_readings:
        # Alerts come from the gateway only.
        entities += [AlertProblemSensor(coordinator), BatteryCalibratingSensor(coordinator),
                     CalibrationWaitingSensor(coordinator)]
    dispatch = entry.runtime_data.dispatch
    if dispatch is not None:
        entities.append(DispatchActiveSensor(coordinator, dispatch))
    if coordinator.max_backup_supported:
        entities.append(BackupEventSensor(coordinator))
    async_add_entities(entities)
    known: set[str] = set()

    @callback
    def add_interfaces() -> None:
        interfaces = ((coordinator.data or {}).get("network") or {}).get("interfaces") or {}
        found = [name for name in INTERNET_INTERFACES if name in interfaces and name not in known]
        known.update(found)
        if found:
            async_add_entities(InternetSensor(coordinator, name) for name in found)

    add_interfaces()
    entry.async_on_unload(coordinator.async_add_listener(add_interfaces))
    remote_added = False

    @callback
    def add_remote_service() -> None:
        """Remote Service Access, once the gateway reports it (the signed
        connection; a gateway that doesn't report it never gets the entity)."""
        nonlocal remote_added
        if not remote_added and isinstance((coordinator.data or {}).get("remote_service"), dict):
            remote_added = True
            async_add_entities([RemoteServiceSensor(coordinator)])

    add_remote_service()
    entry.async_on_unload(coordinator.async_add_listener(add_remote_service))
    updating_added = False

    @callback
    def add_firmware_updating() -> None:
        """Firmware updating, once the gateway's status says whether it is."""
        nonlocal updating_added
        if not updating_added and (coordinator.data or {}).get("firmware_updating") is not None:
            updating_added = True
            async_add_entities([FirmwareUpdatingSensor(coordinator)])

    add_firmware_updating()
    entry.async_on_unload(coordinator.async_add_listener(add_firmware_updating))
    health: set[str] = set()

    @callback
    def add_site_health() -> None:
        """Each health flag, once the gateway's status has it."""
        read = (coordinator.data or {}).get("site_health") or {}
        found = [key for key in SITE_HEALTH_KEYS if key not in health and read.get(key) is not None]
        health.update(found)
        if found:
            async_add_entities(SiteHealthSensor(coordinator, key) for key in found)

    add_site_health()
    entry.async_on_unload(coordinator.async_add_listener(add_site_health))
    if coordinator.cloud_enabled:
        add_when_reported(entry, coordinator, async_add_entities, [
            ("storm_watch_capable", lambda: CloudStateSensor(coordinator, "storm_watch_active", "storm_active")),
            ("grid_services_reported",
             lambda: CloudStateSensor(coordinator, "grid_services_active", "grid_services_active")),
            ("backup_capable_reported",
             lambda: CloudStateSensor(coordinator, "backup_capable", "backup_capable", diagnostic=True)),
            ("permission_to_operate_reported",
             lambda: CloudStateSensor(coordinator, "permission_to_operate", "permission_to_operate",
                                      diagnostic=True)),
        ])
        add_vpp_once(entry, coordinator, lambda: async_add_entities([VppEventActiveSensor(coordinator)]))


class GridConnectedSensor(TedapiEntity, BinarySensorEntity):
    """On while the Powerwall is connected to the grid; off while it runs off
    grid (an outage, or "Go off-grid") and while it syncs to reconnect. An
    off-grid run started here is shown in the attributes."""

    _attr_translation_key = "grid_connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _unrecorded_attributes = frozenset({"last_updated", "read_at"})

    def __init__(self, coordinator: TedapiCoordinator, off_grid: OffGridSession | None) -> None:
        super().__init__(coordinator, "grid_connected")
        self._off_grid = off_grid

    @property
    def _grid_status(self) -> str | None:
        return shown_grid_status(self.data)

    @property
    def available(self) -> bool:
        return super().available and self._grid_status is not None

    @property
    def is_on(self) -> bool:
        return self._grid_status == "UP"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Where the status came from, and when the gateway last gave one
        # (#58): kept while the cloud's is shown.
        attrs: dict[str, Any] = {"grid_status": self._grid_status, "source": self.data.get("grid_status_source"),
                                 "read_at": self.data.get("grid_status_read_at")}
        if self.data.get("cloud_grid_status") is not None:
            attrs.update(source="cloud", last_updated=self.data.get("cloud_grid_updated"))
            if self.data.get("island_status"):
                attrs["island_status"] = self.data["island_status"]
        if self._off_grid is not None:
            attrs.update(self._off_grid.as_dict())
        return attrs


class AlertProblemSensor(TedapiEntity, BinarySensorEntity):
    """On while a Powerwall warning or fault has lasted the problem delay
    (10 minutes unless changed in the options)."""

    _attr_translation_key = "alert_problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "alert_problem")

    @property
    def is_on(self) -> bool:
        return bool(self.data.get("alert_problems"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        texts = self.coordinator.texts
        return {
            "problems": [
                {"alert": name, "description": describe(name, texts)[1], "severity": describe(name, texts)[0]}
                for name in self.data.get("alert_problems") or []
            ],
            "minutes_before_problem": int(self.coordinator.problem_after.total_seconds() // 60),
        }


class BatteryCalibratingSensor(TedapiEntity, BinarySensorEntity):
    """On while the Powerwall calibrates its charge level (see
    CalibrationTracker)."""

    _attr_translation_key = "battery_calibrating"
    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "battery_calibrating")

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("local_ok"))

    @property
    def is_on(self) -> bool:
        # The tracker's: it remembers a request whose calibration has ended.
        return bool((self.data.get("calibration") or {}).get("started"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """When the current calibration started, and when and how the last
        one ended (seen here; kept across restarts)."""
        return dict(self.data.get("calibration") or {})


class CalibrationWaitingSensor(TedapiEntity, BinarySensorEntity):
    """On while the Powerwall has asked for a calibration that doesn't run yet."""

    _attr_translation_key = "calibration_waiting"

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "calibration_waiting")

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("local_ok"))

    @property
    def is_on(self) -> bool:
        return self.data.get("calibration_waiting") is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """When the request was first seen here."""
        return {"since": self.data.get("calibration_waiting")}


class DispatchActiveSensor(TedapiEntity, BinarySensorEntity):
    """On while a dispatch session started by this integration runs."""

    _attr_translation_key = "dispatch_active"

    def __init__(self, coordinator: TedapiCoordinator, dispatch: DispatchSession) -> None:
        super().__init__(coordinator, "dispatch_active")
        self._dispatch = dispatch

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._dispatch.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self._dispatch.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._dispatch.as_dict()
        attrs.pop("active", None)
        return attrs


class BackupEventSensor(TedapiEntity, BinarySensorEntity):
    """On while a backup event runs on the gateway: a max backup started
    here or in the Tesla app, or one Storm Watch scheduled. The Powerwall
    then charges to full and holds it. Read locally over signed v1r."""

    _attr_translation_key = "backup_event"

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "backup_event")

    @property
    def event(self) -> dict[str, Any] | None:
        return self.data.get("backup_event")

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("local_ok")) and self.event is not None

    @property
    def is_on(self) -> bool | None:
        return bool(self.event["active"]) if self.event else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        event = self.event or {}
        return {
            "kind": event.get("kind"),
            "start": event["start"].isoformat() if event.get("start") else None,
            "end": event["end"].isoformat() if event.get("end") else None,
        }


class CloudStateSensor(TedapiCloudEntity, BinarySensorEntity):
    """Storm Watch or grid services active, whether the site can back up the
    house, its permission to operate: as the Tesla cloud reports them."""

    def __init__(self, coordinator: TedapiCoordinator, key: str, value_key: str, *,
                 diagnostic: bool = False) -> None:
        super().__init__(coordinator, key, value_key)
        self._attr_translation_key = key
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self) -> bool | None:
        value = self.extras.get(self._value_key)
        return bool(value) if value is not None else None


class VppEventActiveSensor(TedapiEntity, BinarySensorEntity):
    """On while Tesla runs a VPP event on the site's battery, as its VPP
    programs answer says (event_dispatch_state, #62): Tesla's live status
    doesn't say so. Read every 30 minutes, every 5 around an event."""

    _attr_translation_key = "vpp_event_active"

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "vpp_event_active")

    @property
    def _vpp(self) -> dict[str, Any]:
        return self.data.get("vpp") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self._vpp)

    @property
    def is_on(self) -> bool:
        return bool(self._vpp.get("event_active"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        vpp = self._vpp
        return {"event_dispatch_state": vpp.get("dispatch_state"),
                "participation_state": vpp.get("participation_state"),
                "program_type": vpp.get("program_type"), "priority": vpp.get("priority")}


class RemoteServiceSensor(TedapiEntity, BinarySensorEntity):
    """On while Remote Service Access is on in the Tesla app (Settings →
    Manage Access): Tesla's cloud may then send the gateway commands, which
    is what battery commands through the cloud need (option). From the
    gateway's own status, read every 5 minutes; `expires` says until when,
    and `opened_by_integration` whether the option opened this window."""

    _attr_translation_key = "remote_service_access"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "remote_service_access")

    @property
    def _grant(self) -> dict[str, Any]:
        grant = self.data.get("remote_service")
        return grant if isinstance(grant, dict) else {}

    @property
    def available(self) -> bool:
        return super().available and self._grant.get("enabled") is not None

    @property
    def is_on(self) -> bool:
        return bool(self._grant.get("enabled"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"expires": self._grant.get("expires"),
                "opened_by_integration": self.coordinator.remote_service_ours(self._grant)}


class SiteHealthSensor(TedapiEntity, BinarySensorEntity):
    """One of the gateway's own health flags, from its status at each full
    reading: Grid OK and Microgrid OK (it finds the grid, and its own supply
    to the home, in order), Grid contactor closed (`island_mode`: the mode
    the gateway is set to), Site running (off after a shutdown, with
    `shutdown_reasons`) and Site manager running. Off by default."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: TedapiCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._key = key
        self._attr_translation_key = key
        if key in ("site_running", "site_manager_running"):
            self._attr_device_class = BinarySensorDeviceClass.RUNNING

    @property
    def _health(self) -> dict[str, Any]:
        return self.data.get("site_health") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("local_ok")) and self._health.get(self._key) is not None

    @property
    def is_on(self) -> bool:
        return bool(self._health.get(self._key))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._key == "site_running":
            return {"shutdown_reasons": self._health.get("shutdown_reasons")}
        if self._key == "grid_contactor_closed":
            return {"island_mode": self._health.get("island_mode")}
        return None


class FirmwareUpdatingSensor(TedapiEntity, BinarySensorEntity):
    """On while the gateway installs firmware on one of its components, from
    its own status. Off by default: read every 5 minutes while this or one
    of the component firmware sensors is enabled."""

    _attr_translation_key = "firmware_updating"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, "firmware_updating")

    @property
    def available(self) -> bool:
        return (super().available and bool(self.data.get("local_ok"))
                and self.data.get("firmware_updating") is not None)

    @property
    def is_on(self) -> bool:
        return bool(self.data.get("firmware_updating"))


class InternetSensor(TedapiEntity, BinarySensorEntity):
    """On while the gateway reaches the internet over one network interface
    (the network status, read every few minutes)."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: TedapiCoordinator, interface: str) -> None:
        super().__init__(coordinator, f"{interface}_internet")
        self._interface = interface
        self._attr_translation_key = f"{interface}_internet"

    @property
    def _values(self) -> dict[str, Any]:
        return (((self.data.get("network") or {}).get("interfaces") or {}).get(self._interface)) or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("local_ok")) and bool(self._values)

    @property
    def is_on(self) -> bool:
        return bool(self._values.get("internet"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        values = self._values
        return {"enabled": values.get("enabled"), "connected": values.get("connected"),
                "tesla": values.get("tesla"), "state": values.get("state")}
