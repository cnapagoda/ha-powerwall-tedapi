"""Gateway features read and set through aiopytedapi: the gateway's network
status, the site's import and export limits, the battery calibration delay,
the keys registered with the gateway, the firmware and state of its
components, and the load programs of its controllable devices.

The polling, the settings and the dispatch go through aiopytedapi too, from
the coordinator's worker threads (client.py). These features are awaited
directly: an async client on Home Assistant's own aiohttp session, so
nothing here blocks the event loop.

Reads run every EXTRAS_SECONDS, apart from the main poll, and a failed read
keeps the last values. Commands need the signed (v1r) connection.
"""
from __future__ import annotations

from datetime import UTC, datetime
import logging
import re
import time
from typing import Any

from aiopytedapi import (
    WIFI_HOST,
    MessageFaultError,
    NotSupportedError,
    RemoteServiceAccess,
    RsaKey,
    SiteLimits,
    TedapiClient,
    TedapiError,
)
from aiopytedapi.vitals import component_signal_value
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import gateway
from .const import MODE_V1R
from .privacy import scrub

_LOGGER = logging.getLogger(__name__)

# How often the network status, the registered keys and the calibration
# delay status are read (seconds). They change rarely; each is one request.
EXTRAS_SECONDS = 300
# Fingerprint characters shown for a key: enough to tell keys apart and to
# remove one, without listing the whole fingerprint.
FINGERPRINT_CHARS = 16
# The interfaces as aiopytedapi names them, and as the entities name them.
INTERFACES = {"wifi": "wifi", "eth": "ethernet", "gsm": "cellular"}
# Where the gateway's status says firmware is being installed: on a Powerwall
# 3's components, and on the others (Powerwall 2, Backup Gateway).
UPDATE_BUSES = ("pw3Can", "esCan")
# A site without a load program is asked again this often (seconds): most
# have no device that could have one.
PROGRAMS_EMPTY_SECONDS = 3600
# The edges of a load program's schedule.
PROGRAM_EDGES = ("start", "end", "expiry")
# The part number a Powerwall 3 has in its DIN.
POWERWALL_3 = "1707000"
# What the gateway's config says about the grid connection (site_details).
SITE_DETAIL_KEYS = ("grid_code", "country", "distributor", "utility")
# The gateway's health flags (site_health), each a binary sensor.
SITE_HEALTH_KEYS = ("grid_ok", "microgrid_ok", "grid_contactor_closed", "site_running", "site_manager_running")
# The entities made from the component reads, by the key in their unique id.
COMPONENT_KEYS = frozenset({"firmware_updating", "inverter_firmware", "safety_firmware", "batteries_connected"})
BATTERY_FIRMWARE_KEY = re.compile(r"battery_\d+_firmware")


def load_key(path: str) -> RsaKey:
    """The signing key from its PEM file (blocking: run in the executor)."""
    with open(path, "rb") as file:
        return RsaKey.from_pem(file.read())


def remote_service(status: Any) -> dict[str, Any] | None:
    """Remote Service Access (Tesla app → Settings → Manage Access), as the
    gateway reports it in its status (system.supportMode.remoteService):
    whether Tesla's cloud may send it commands, and until when (UTC). None
    when the gateway doesn't report it."""
    access = RemoteServiceAccess.from_device_controller(status)
    if access is None:
        return None
    return {"enabled": access.enabled,
            "expires": access.expires.astimezone(UTC).isoformat() if access.expires else None}


def component_key(key: str) -> bool:
    """Whether an entity with this key is made from the component reads."""
    return key in COMPONENT_KEYS or BATTERY_FIRMWARE_KEY.fullmatch(key) is not None


def firmware_updating(status: Any) -> bool | None:
    """Whether the gateway is installing firmware on one of its components,
    from its status; None when it doesn't say."""
    flags = []
    for bus in UPDATE_BUSES:
        update = _dict(_dict(_dict(status).get(bus)).get("firmwareUpdate")).get("isUpdating")
        if isinstance(update, bool):
            flags.append(update)
    return any(flags) if flags else None


def _program_edge(edge: Any) -> dict[str, Any] | None:
    """One edge of a load program's schedule: the conditions the gateway
    gave it, its time as "time" (UTC). None for an edge without any."""
    values = {key: value for key, value in _dict(edge).items() if value is not None}
    seconds = values.pop("timestamp", None)
    if isinstance(seconds, int) and not isinstance(seconds, bool):
        values["time"] = datetime.fromtimestamp(seconds, UTC).isoformat()
    return values or None


def load_programs(answer: Any) -> dict[str, list[dict[str, Any]]] | None:
    """The load programs of the site's controllable devices (Backup Switch,
    smart breakers), from the gateway's answer as a dict: {"active": [...],
    "inactive": [...]}, each program with its device, its priority, the
    contactor state it asks for and the schedule edges it has. None when no
    device has a program."""
    programs: dict[str, list[dict[str, Any]]] = {}
    for kind in ("active", "inactive"):
        found = _dict(answer).get(kind)
        programs[kind] = [
            {"device_id": program.get("device_id"), "priority": program.get("priority"),
             "contactor_state": program.get("contactor_state"),
             **{edge: values for edge in PROGRAM_EDGES if (values := _program_edge(program.get(edge)))}}
            for program in (found if isinstance(found, (list, tuple)) else ()) if isinstance(program, dict)]
    return programs if any(programs.values()) else None


def site_details(config: Any) -> dict[str, str] | None:
    """The grid connection the gateway was set up for, from its own config:
    the grid code, the country, the distributor and the utility, each only
    when the config has it as text ("*" is the gateway's placeholder for
    none). None when it has none of them."""
    info = _dict(_dict(config).get("site_info"))
    details = {key: value.strip() for key in SITE_DETAIL_KEYS
               if isinstance(value := info.get(key), str) and value.strip() not in ("", "*")}
    return details or None


def site_health(status: Any) -> dict[str, Any] | None:
    """The gateway's own health flags, from its status: whether it finds the
    grid and its own supply to the home (the microgrid) in order, whether
    the grid contactor is closed, and whether the site and its site manager
    run; with the island mode and the reasons for a shutdown. A flag the
    status doesn't have is None; None when it has none of them."""
    control = _dict(_dict(status).get("control"))
    islanding, shutdown = _dict(control.get("islanding")), _dict(control.get("siteShutdown"))
    manager = _dict(_dict(_dict(status).get("system")).get("sitemanagerStatus"))

    def flag(value: Any) -> bool | None:
        return value if isinstance(value, bool) else None

    shut_down = flag(shutdown.get("isShutDown"))
    health = {
        "grid_ok": flag(islanding.get("gridOK")),
        "microgrid_ok": flag(islanding.get("microGridOK")),
        "grid_contactor_closed": flag(islanding.get("contactorClosed")),
        "site_running": None if shut_down is None else not shut_down,
        "site_manager_running": flag(manager.get("isRunning")),
    }
    if all(value is None for value in health.values()):
        return None
    reasons = shutdown.get("reasons")
    return {**health, "island_mode": _text(islanding.get("customerIslandMode")),
            "shutdown_reasons": [str(reason) for reason in reasons] if isinstance(reasons, list) else []}


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any, prefix: str = "") -> str | None:
    """A text the gateway reports, as the entities show it: in lower case,
    without the component's prefix ("Pch_Active" -> "active")."""
    if not isinstance(value, str) or not value:
        return None
    return value.lower().removeprefix(prefix)


def component_values(answer: Any) -> dict[str, Any] | None:
    """A Powerwall 3's components as the entities read them, from its own
    answer: the firmware build (a git hash) and the state of its inverter, its
    safety controller and each battery (1 is its own, then the Expansion
    Packs; empty slots are left out, serial numbers too), and how many
    batteries are connected. None for an answer without an inverter."""
    groups = _dict(_dict(answer).get("components"))
    pch, pws, baggr = groups.get("pch"), groups.get("pws"), groups.get("baggr")
    if not pch:
        return None
    batteries = []
    hvps = groups.get("hvp")
    for slot, hvp in enumerate(hvps if isinstance(hvps, list) else []):
        firmware = _text(component_signal_value([hvp], "HVP_appGitHash"))
        state = _text(component_signal_value([hvp], "HVP_State"), "hvp_")
        if firmware is None and state is None:
            continue
        batteries.append({
            "number": slot + 1, "firmware": firmware, "state": state,
            "connection": _text(component_signal_value(baggr, f"BAGGR_LOG_BattConnectionStatus{slot}")),
            "part_number": hvp.get("partNumber") or None,
        })

    def count(name: str) -> int | None:
        value = component_signal_value(baggr, name)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    return {
        "inverter": {"firmware": _text(component_signal_value(pch, "PCH_appGitHash")),
                     "state": _text(component_signal_value(pch, "PCH_State"), "pch_")},
        "safety": {"firmware": _text(component_signal_value(pws, "PWS_appGitHash"))},
        "batteries": batteries,
        "connected": {"connected": count("BAGGR_NumBatteriesConnected"),
                      "present": count("BAGGR_NumBatteriesPresent"),
                      "expected": count("BAGGR_NumBatteriesExpected"),
                      "state": _text(component_signal_value(baggr, "BAGGR_State"), "baggr_")},
    }


def network_values(status: Any) -> dict[str, Any]:
    """The network status as the entities read it: the interface carrying
    the default route, and per interface its state and signal."""
    interfaces: dict[str, dict[str, Any]] = {}
    for name, label in INTERFACES.items():
        interface = getattr(status, name, None)
        if interface is None:
            continue
        interfaces[label] = {
            "enabled": interface.enabled,
            "connected": interface.connected_physical,
            "internet": interface.connected_internet,
            "tesla": interface.connected_tesla,
            "signal": interface.signal_strength_percent,
            "state": interface.device_state.removeprefix("NETWORK_DEVICE_STATE_").lower(),
        }
    active = status.active
    return {"active": INTERFACES.get(active) if active else "none", "interfaces": interfaces}


def keys_values(clients: Any, current_key: bytes | None) -> dict[str, Any]:
    """The registered keys: how many in each state, the state of the key this
    integration signs with, and each key's short fingerprint, type, roles and
    state (the roles say what a key may do). Descriptions and public keys are
    left out."""
    keys = []
    states: dict[str, int] = {}
    this_key: str | None = None
    for client in clients.clients:
        state = client.state.removeprefix("AUTHORIZED_CLIENT_STATE_").lower()
        states[state] = states.get(state, 0) + 1
        mine = current_key is not None and client.public_key == current_key
        if mine:
            this_key = state
        keys.append({
            "fingerprint": client.fingerprint[:FINGERPRINT_CHARS],
            "type": client.type.removeprefix("AUTHORIZED_CLIENT_TYPE_").lower(),
            "roles": [role.removeprefix("AUTHORIZATION_ROLE_").lower() for role in client.roles],
            "state": state,
            "added": client.added_time.isoformat() if client.added_time else None,
            "this_key": mine,
        })
    return {"count": len(keys), "states": states, "this_key": this_key, "keys": keys}


class GatewayExtras:
    """aiopytedapi clients for one gateway, and the last values read."""

    def __init__(self, hass: HomeAssistant, *, mode: str, host: str, gw_pwd: str, rsa_key_path: str,
                 full_login: bool = False, wifi_host: str = "", din: str | None = None,
                 customer_pwd: str = "", customer_login: bool = True) -> None:
        self.hass = hass
        self.signed_supported = mode == MODE_V1R
        self._host = host
        self._gw_pwd = gw_pwd
        self._rsa_key_path = rsa_key_path
        self._full_login = full_login
        self._customer_pwd = customer_pwd
        self._customer_login = customer_login
        self._din = din
        # The Gateway Wi-Fi (password) connection: the gateway itself in
        # Wi-Fi mode, else the Wi-Fi fallback or a gateway reached on its
        # own Wi-Fi address. A Powerwall 2 gives the network status only here.
        if mode != MODE_V1R:
            self._wifi_host = host
        elif wifi_host:
            self._wifi_host = wifi_host
        else:
            self._wifi_host = host if host == WIFI_HOST else ""
        self._signed: TedapiClient | None = None
        self._wifi: TedapiClient | None = None
        self._key_failed = False
        # The signed connection answered the network status with a message
        # fault (a Powerwall 2): use the Wi-Fi connection, or stop asking.
        self._network_signed = True
        self.network_supported = True
        # None until read; False once the firmware says it doesn't do it.
        self.calibration_supported: bool | None = None
        self.network: dict[str, Any] | None = None
        self.keys: dict[str, Any] | None = None
        self.calibration: dict[str, Any] | None = None
        self.site_limits: dict[str, Any] | None = None
        # Whether firmware is being installed, and the components of a
        # Powerwall 3 that is the gateway: None until read.
        self.firmware_updating: bool | None = None
        self.components: dict[str, Any] | None = None
        # The gateway answered for them since the start.
        self.components_read = False
        # The load programs of the controllable devices: None without one.
        # False once the firmware says it doesn't report them.
        self.programs: dict[str, Any] | None = None
        self.programs_supported: bool | None = None
        self._programs_at: float | None = None
        self._read_at: float | None = None

    # ------------------------------------------------------------------
    # Clients
    # ------------------------------------------------------------------

    @property
    def has_wifi(self) -> bool:
        return bool(self._wifi_host and self._gw_pwd)

    async def async_signed(self) -> TedapiClient | None:
        """The signed client, built on first use; None in Wi-Fi mode or when
        the key file can't be read (logged once)."""
        if not self.signed_supported or self._key_failed:
            return None
        if self._signed is None:
            try:
                key = await self.hass.async_add_executor_job(load_key, self._rsa_key_path)
            except (OSError, ValueError) as err:
                self._key_failed = True
                _LOGGER.warning("The signing key can't be read (%s): network status, registered keys "
                                "and site limits can't use the signed connection", scrub(err))
                return None
            # Without the customer login: the key and the DIN alone.
            password = None if not self._customer_login else self._customer_pwd or (
                gateway.customer_password(self._gw_pwd, self._full_login) if self._gw_pwd else None)
            self._signed = TedapiClient.signed(async_get_clientsession(self.hass), self._host, key,
                                               password=password, din=self._din)
        return self._signed

    def wifi_client(self) -> TedapiClient | None:
        """The Gateway Wi-Fi (password) client, or None without one. Read-only."""
        if not self.has_wifi:
            return None
        if self._wifi is None:
            self._wifi = TedapiClient.wifi(async_get_clientsession(self.hass), self._gw_pwd,
                                           host=self._wifi_host, din=self._din)
        return self._wifi

    async def _reader(self) -> TedapiClient | None:
        return await self.async_signed() or self.wifi_client()

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def due(self) -> bool:
        return self._read_at is None or time.monotonic() - self._read_at >= EXTRAS_SECONDS

    async def async_read(self, *, limits: bool, components: bool = False) -> None:
        """Read what is due. limits=True also reads the site limits (when
        the main poll doesn't read the gateway's config), components=True
        the firmware and state of the components. A failed read keeps the
        last values."""
        self._read_at = time.monotonic()
        await self._read_network()
        await self._read_keys()
        await self._read_calibration()
        if limits:
            await self._read_limits()
        if components:
            await self._read_components()
        await self._read_programs()

    async def _read_network(self) -> None:
        if not self.network_supported:
            return
        signed = await self.async_signed() if self._network_signed else None
        client = signed or self.wifi_client()
        if client is None:
            self.network_supported = False
            return
        try:
            status = await client.get_network_status()
        except MessageFaultError as err:
            if client is not signed:
                _LOGGER.debug("Network status read failed: %s", err)
                return
            # A Powerwall 2 answers it only over the Gateway Wi-Fi.
            self._network_signed = False
            self.network_supported = self.has_wifi
            _LOGGER.debug("Network status over the signed connection: %s; %s", err,
                          "using the Gateway Wi-Fi" if self.has_wifi else "not read again")
            if self.has_wifi:
                await self._read_network()
            return
        except TedapiError as err:
            _LOGGER.debug("Network status read failed: %s", err)
            return
        self.network = network_values(status)

    async def _read_keys(self) -> None:
        client = await self._reader()
        if client is None:
            return
        try:
            clients = await client.get_authorized_clients()
        except TedapiError as err:
            _LOGGER.debug("Registered keys read failed: %s", err)
            return
        self.keys = keys_values(clients, client.current_key if client.signed_connection else None)

    async def _read_calibration(self) -> None:
        if self.calibration_supported is False:
            return
        client = await self.async_signed()
        if client is None:
            return
        try:
            status = await client.get_battery_calibration_delay_status()
        except NotSupportedError:
            self.calibration_supported = False
            _LOGGER.debug("The gateway's firmware doesn't report the calibration delay status")
            return
        except TedapiError as err:
            _LOGGER.debug("Calibration delay status read failed: %s", err)
            return
        self.calibration_supported = True
        self.calibration = status.to_dict()

    async def _read_programs(self) -> None:
        """The load programs, with the other reads while a device has one;
        a site without any is asked again every PROGRAMS_EMPTY_SECONDS."""
        if self.programs_supported is False:
            return
        if (self.programs is None and self._programs_at is not None
                and time.monotonic() - self._programs_at < PROGRAMS_EMPTY_SECONDS):
            return
        client = await self.async_signed()
        if client is None:
            return
        self._programs_at = time.monotonic()
        try:
            answer = await client.get_device_programs()
        except NotSupportedError:
            self.programs_supported = False
            _LOGGER.debug("The gateway's firmware doesn't report load programs")
            return
        except TedapiError as err:
            _LOGGER.debug("Load programs read failed: %s", err)
            return
        self.programs_supported = True
        self.programs = load_programs(answer.to_dict())

    async def _read_limits(self) -> None:
        client = await self._reader()
        if client is None:
            return
        try:
            self.site_limits = (await client.get_site_limits()).to_dict()
        except TedapiError as err:
            _LOGGER.debug("Site limits read failed: %s", err)

    async def _read_components(self) -> None:
        """Whether firmware is being installed (any gateway), and the
        components of a Powerwall 3 that is the gateway itself. Other
        Powerwall 3s of the site aren't asked."""
        client = await self._reader()
        if client is None:
            return
        try:
            self.firmware_updating = firmware_updating(await client.get_device_controller())
        except TedapiError as err:
            _LOGGER.debug("Firmware update status read failed: %s", err)
            return
        self.components_read = True
        if not (self._din or "").startswith(POWERWALL_3):
            return
        try:
            values = component_values(await client.get_components())
        except TedapiError as err:
            _LOGGER.debug("Components read failed: %s", err)
            return
        if values is not None:
            self.components = values

    # ------------------------------------------------------------------
    # Commands (signed connection; the caller checks signed_supported)
    # ------------------------------------------------------------------

    async def _command_client(self) -> TedapiClient:
        client = await self.async_signed()
        if client is None:
            raise TedapiError("the signing key can't be read")
        return client

    async def async_set_site_limit(self, direction: str, kilowatts: float | None) -> dict[str, Any]:
        client = await self._command_client()
        if direction == "import":
            limits: SiteLimits = await client.set_import_limit(kilowatts)
        else:
            limits = await client.set_export_limit(kilowatts)
        self.site_limits = limits.to_dict()
        return self.site_limits

    async def async_delay_calibration(self, hours: int) -> dict[str, Any] | None:
        client = await self._command_client()
        await client.delay_battery_calibration(hours)
        # The status after the delay, where the firmware reports it.
        self.calibration_supported = None
        await self._read_calibration()
        return self.calibration

    async def async_remove_key(self, fingerprint: str) -> dict[str, Any] | None:
        """Remove the one key whose fingerprint starts with fingerprint. The
        key this integration signs with is refused (ValueError)."""
        client = await self._command_client()
        await client.remove_authorized_client(fingerprint)
        await self._read_keys()
        return self.keys
