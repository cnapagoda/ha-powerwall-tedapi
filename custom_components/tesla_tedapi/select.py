"""Operation mode, grid export and Time-Based Control strategy settings."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback

from .const import GRID_EXPORT_MODES, OPERATION_MODES, TOU_STRATEGIES, TOU_STRATEGY
from .coordinator import TedapiConfigEntry, TedapiCoordinator
from .entity import AddConfigEntryEntitiesCallback, TedapiControlEntity, TedapiEntity

# One setting change at a time per platform.
PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class TedapiSelectEntityDescription(SelectEntityDescription):
    data_key: str
    set_fn: Callable[[TedapiCoordinator, str], Awaitable[None]]


SELECTS = (
    TedapiSelectEntityDescription(
        key="operation_mode",
        translation_key="operation_mode",
        options=list(OPERATION_MODES),
        data_key="operation_mode",
        set_fn=lambda c, v: c.async_set_mode(v),
    ),
    TedapiSelectEntityDescription(
        key="grid_export",
        translation_key="grid_export",
        options=list(GRID_EXPORT_MODES),
        data_key="grid_export",
        set_fn=lambda c, v: c.async_set_grid_export(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TedapiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    if coordinator.control_enabled:
        async_add_entities(TedapiSelect(coordinator, d) for d in SELECTS)
    if coordinator.local_commands:
        # Once the gateway's config first has a strategy: a site that never
        # used Time-Based Control may have none.
        added = False

        @callback
        def add_strategy() -> None:
            nonlocal added
            if not added and (coordinator.data or {}).get(TOU_STRATEGY) is not None:
                added = True
                async_add_entities([TouStrategySelect(coordinator)])

        add_strategy()
        entry.async_on_unload(coordinator.async_add_listener(add_strategy))


class TedapiSelect(TedapiControlEntity, SelectEntity):
    entity_description: TedapiSelectEntityDescription

    def __init__(self, coordinator: TedapiCoordinator, description: TedapiSelectEntityDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def current_option(self) -> str | None:
        value = self.data.get(self.entity_description.data_key)
        return value if value in self.options else None

    async def async_select_option(self, option: str) -> None:
        await self.entity_description.set_fn(self.coordinator, option)


class TouStrategySelect(TedapiEntity, SelectEntity):
    """Time-Based Control's strategy (the Tesla app's Cost Saving and
    Balanced), in the gateway's config: read and changed over the signed
    connection only. Unknown while the gateway holds another value."""

    _attr_translation_key = TOU_STRATEGY
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(TOU_STRATEGIES)

    def __init__(self, coordinator: TedapiCoordinator) -> None:
        super().__init__(coordinator, TOU_STRATEGY)

    @property
    def available(self) -> bool:
        return super().available and bool(self.data.get("local_ok")) and self.data.get(TOU_STRATEGY) is not None

    @property
    def current_option(self) -> str | None:
        value = self.data.get(TOU_STRATEGY)
        return value if value in self.options else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Whether a strategy chosen here is missing from the Powerwall and
        how often it was written back, as for the settings it drops."""
        last = self.data.get(f"{TOU_STRATEGY}_last_restored")
        return {"missing_on_powerwall": bool(self.data.get(f"{TOU_STRATEGY}_missing")),
                "restored_count": self.data.get(f"{TOU_STRATEGY}_restores", 0),
                "last_restored": last.isoformat() if last else None}

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_tou_strategy(option)
