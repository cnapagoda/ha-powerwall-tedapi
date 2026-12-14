"""Fixable repairs: sign in to Tesla again when a cloud backup stops working,
and hide the missing-follower repair for 90 days."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
import voluptuous as vol

from . import tesla_cloud
from .config_flow import FLEET_SIGNIN, TeslaLoginMixin
from .const import DOMAIN, FOLLOWER_HIDDEN_SNOOZE_DAYS, FOLLOWER_HIDDEN_UNTIL


class CloudLoginRepairFlow(TeslaLoginMixin, RepairsFlow):
    """Paste a new Tesla callback address; the token cache is replaced and the
    entry reloaded."""

    def __init__(self, entry_id: str) -> None:
        self._init_login()
        self._entry_id = entry_id
        self._din: str | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        self._din = entry.unique_id
        return await self.async_step_login()

    async def _async_logged_in(self, site: tesla_cloud.EnergySite) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is not None:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, **self._account_data(site)})
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(data={})


class FleetSigninRepairFlow(RepairsFlow):
    """Sign in to the Fleet API (Tesla Fleet or Teslemetry). The sign-in runs
    as a reauthentication of the entry: Tesla Fleet's OAuth can only finish
    in a config flow. Ends with an abort, so the repair stays until the
    sign-in has worked (the reload after it clears the repair)."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")
        if user_input is not None:
            entry.async_start_reauth(self.hass, data={**entry.data, FLEET_SIGNIN: True})
            return self.async_abort(reason="fleet_signin_started")
        return self.async_show_form(step_id="init", data_schema=vol.Schema({}))


class FollowerHiddenRepairFlow(RepairsFlow):
    """Hide the missing-follower repair for 90 days.

    The step description is the same explanation the repair already shows.
    The snooze ends early when the followers come back, so the next gap is
    reported again."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    def _entry(self):
        return self.hass.config_entries.async_get_entry(self._entry_id)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        entry = self._entry()
        if entry is None:
            return self.async_abort(reason="entry_gone")
        if user_input is not None:
            runtime = getattr(entry, "runtime_data", None)
            if runtime is not None:
                await runtime.coordinator.async_snooze_follower_issue()
            else:
                await _async_snooze_stored(self.hass, entry.entry_id)
                ir.async_delete_issue(self.hass, DOMAIN, f"powerwall_follower_hidden_{entry.entry_id}")
            return self.async_create_entry(data={})
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, f"powerwall_follower_hidden_{self._entry_id}")
        placeholders = {"count": "1", "wifi_host": ""}
        if issue is not None and issue.translation_placeholders:
            placeholders.update(issue.translation_placeholders)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({}),
            description_placeholders=placeholders,
        )


async def _async_snooze_stored(hass: HomeAssistant, entry_id: str) -> None:
    """The same snooze the coordinator keeps, for an entry that isn't loaded."""
    store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry_id}")
    data = await store.async_load() or {}
    until = dt_util.utcnow() + timedelta(days=FOLLOWER_HIDDEN_SNOOZE_DAYS)
    data[FOLLOWER_HIDDEN_UNTIL] = until.isoformat()
    await store.async_save(data)


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    if issue_id.startswith("powerwall_follower_hidden"):
        entry_id = (data or {}).get("entry_id") or issue_id.removeprefix("powerwall_follower_hidden_")
        return FollowerHiddenRepairFlow(str(entry_id))
    entry_id = (data or {})["entry_id"]
    if issue_id.startswith("cloud_login"):
        return CloudLoginRepairFlow(entry_id)
    return FleetSigninRepairFlow(entry_id)
