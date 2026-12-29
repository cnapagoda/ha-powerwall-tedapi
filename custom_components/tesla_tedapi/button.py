"""Buttons for the local commands that end something: a battery dispatch, a
max backup, and an off-grid run (reconnect to the grid); those that start a
max backup or a freeze, and one that postpones a battery calibration.

They do what the matching actions do, so they're on dashboards without a
script. Signed connection only, like those actions. The button to go
off-grid is disabled by default (one press disconnects the house) and comes
with its reconnect plan: a fixed time and a battery level."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant

from .const import (
    CALIBRATION_BUTTON_HOURS,
    DISPATCH_MAX_SECONDS,
    FREEZE_DIRECTIONS,
    MAX_BACKUP_BUTTON_MINUTES,
    OFF_GRID_BUTTON_MIN_SOC,
    OFF_GRID_BUTTON_MINUTES,
)
from .coordinator import TedapiConfigEntry, TedapiRuntimeData
from .entity import AddConfigEntryEntitiesCallback, TedapiEntity

# Commands to the Powerwall go one at a time.
PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class TedapiButtonEntityDescription(ButtonEntityDescription):
    press_fn: Callable[[TedapiRuntimeData], Awaitable[object]]
    # When it can be pressed, besides a gateway that answers.
    available_fn: Callable[[dict[str, Any]], bool] = lambda data: True


def _can_delay_calibration(data: dict[str, Any]) -> bool:
    """While a calibration runs (Battery calibrating) or waits (Battery
    calibration waiting), unless the gateway says no delay is left. Not every firmware says how many are.
    A delay can't be taken back, so the button isn't offered at other times."""
    left = (data.get("calibration_delay") or {}).get("calibration_delays_left")
    pending = (data.get("calibration") or {}).get("started") or data.get("calibration_waiting")
    return bool(pending) and (left is None or left > 0)


def _can_mark_calibration_done(data: dict[str, Any]) -> bool:
    """While a calibration waits (Battery calibration waiting) and none runs."""
    return data.get("calibration_waiting") is not None and not (data.get("calibration") or {}).get("started")


async def _go_off_grid(runtime: TedapiRuntimeData) -> object:
    """go_off_grid with a reconnect plan: after OFF_GRID_BUTTON_MINUTES, or
    when the battery falls to OFF_GRID_BUTTON_MIN_SOC (the backup reserve, if
    that is higher). Refused at or below that level, and while not on the
    grid, like the action."""
    reserve = (runtime.coordinator.data or {}).get("reserve")
    floor = float(OFF_GRID_BUTTON_MIN_SOC)
    if isinstance(reserve, (int, float)) and not isinstance(reserve, bool):
        floor = max(floor, float(reserve))
    return await runtime.off_grid.async_go_off_grid(OFF_GRID_BUTTON_MINUTES, floor)  # type: ignore[union-attr]


def _freeze_button(direction: str) -> TedapiButtonEntityDescription:
    """freeze_battery in one direction with the action's defaults, for the
    longest a dispatch runs (24 hours) or until Stop battery dispatch."""
    return TedapiButtonEntityDescription(
        key=f"freeze_{direction}",
        translation_key=f"freeze_{direction}",
        press_fn=lambda rt: rt.dispatch.async_start(  # type: ignore[union-attr]
            0, DISPATCH_MAX_SECONDS, None, None, freeze=direction),
    )


# The buttons that send battery dispatch commands, which a cloud-only entry
# can send through Tesla's cloud too; so can it a max backup, and with its
# own option the grid contactor's commands.
DISPATCH_BUTTONS = frozenset({"stop_dispatch", "freeze_charge_only", "freeze_discharge_only"})
MAX_BACKUP_BUTTONS = frozenset({"start_max_backup", "cancel_max_backup"})
OFF_GRID_BUTTONS = frozenset({"go_off_grid", "reconnect_grid"})

BUTTONS: tuple[TedapiButtonEntityDescription, ...] = (
    TedapiButtonEntityDescription(
        key="stop_dispatch",
        translation_key="stop_dispatch",
        # Also clears a dispatch left over from before a restart.
        press_fn=lambda rt: rt.dispatch.async_stop(),  # type: ignore[union-attr]
    ),
    *(_freeze_button(direction) for direction in FREEZE_DIRECTIONS),
    TedapiButtonEntityDescription(
        key="start_max_backup",
        translation_key="start_max_backup",
        # A fixed length; the action takes any. Cancel max backup ends it.
        press_fn=lambda rt: rt.coordinator.async_max_backup(MAX_BACKUP_BUTTON_MINUTES),
    ),
    TedapiButtonEntityDescription(
        key="cancel_max_backup",
        translation_key="cancel_max_backup",
        press_fn=lambda rt: rt.coordinator.async_max_backup(None),
    ),
    TedapiButtonEntityDescription(
        key="go_off_grid",
        translation_key="go_off_grid",
        # One press opens the grid contactor, without the action's confirm.
        entity_registry_enabled_default=False,
        press_fn=_go_off_grid,
        available_fn=lambda data: data.get("grid_status") == "UP",
    ),
    TedapiButtonEntityDescription(
        key="reconnect_grid",
        translation_key="reconnect_grid",
        press_fn=lambda rt: rt.off_grid.async_reconnect(),  # type: ignore[union-attr]
    ),
    TedapiButtonEntityDescription(
        key="delay_calibration",
        translation_key="delay_calibration",
        press_fn=lambda rt: rt.coordinator.async_delay_calibration(CALIBRATION_BUTTON_HOURS),
        available_fn=_can_delay_calibration,
    ),
    TedapiButtonEntityDescription(
        key="calibration_done",
        translation_key="calibration_done",
        press_fn=lambda rt: rt.coordinator.async_calibration_done(),
        available_fn=_can_mark_calibration_done,
    ),
)
# Nothing is sent to the Powerwall: for every entry that reads the gateway.
READ_ONLY_BUTTONS = frozenset({"calibration_done"})


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TedapiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    runtime = entry.runtime_data
    coordinator = runtime.coordinator
    if coordinator.local_commands:
        async_add_entities(TedapiButton(runtime, description) for description in BUTTONS)
        return
    reads = READ_ONLY_BUTTONS if coordinator.gateway_readings else frozenset()
    # Through Tesla's cloud (cloud only): the buttons of what its options allow.
    keys = ((DISPATCH_BUTTONS if coordinator.dispatch_supported else frozenset())
            | (MAX_BACKUP_BUTTONS if coordinator.max_backup_supported else frozenset())
            | (OFF_GRID_BUTTONS if coordinator.off_grid_supported else frozenset()) | reads)
    async_add_entities(TedapiButton(runtime, description) for description in BUTTONS if description.key in keys)


class TedapiButton(TedapiEntity, ButtonEntity):
    """A local command button; unavailable while the gateway can't be reached
    (the command would fail)."""

    entity_description: TedapiButtonEntityDescription

    def __init__(self, runtime: TedapiRuntimeData, description: TedapiButtonEntityDescription) -> None:
        super().__init__(runtime.coordinator, description.key)
        self.entity_description = description
        self._runtime = runtime

    @property
    def available(self) -> bool:
        return (super().available and bool(self.data.get("local_ok"))
                and self.entity_description.available_fn(self.data))

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self._runtime)
