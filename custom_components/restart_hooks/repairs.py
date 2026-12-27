"""Repair flows that clear a hook-failure warning (D20)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import probatio
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from . import _owner_locked, _write_marker
from .const import DOMAIN, SAVE_DRAIN_TIMEOUT
from .issues import hook_issue_id
from .store import RestartHooksStore


async def async_create_fix_flow(
    hass: HomeAssistant,  # noqa: ARG001 - platform signature
    issue_id: str,
    data: dict[str, Any] | None,  # noqa: ARG001 - platform signature
) -> RepairsFlow:
    """Create the clear-warning fix flow for a hook-failure issue."""
    return ClearHookWarningFlow(issue_id)


def _backs_issue(hass: HomeAssistant, key: str, issue_id: str) -> bool:
    """Whether an outstanding key is the failure an issue was raised for."""
    hook, _, ref = key.partition(":")
    return hook in ("pre", "post") and hook_issue_id(hass, hook, ref) == issue_id


class ClearHookWarningFlow(RepairsFlow):
    """Confirm once, then clear one hook failure warning."""

    def __init__(self, issue_id: str) -> None:
        """Initialize."""
        self._issue_id = issue_id

    async def _backed_by_failure(self) -> bool:
        """Whether the issue's failure is still outstanding (runtime or store)."""
        hass = self.hass
        for entry in hass.config_entries.async_entries(DOMAIN):
            outstanding = getattr(
                getattr(entry, "runtime_data", None), "outstanding", None
            )
            if isinstance(outstanding, dict) and any(
                _backs_issue(hass, key, self.issue_id) for key in outstanding
            ):
                return True
        try:
            marker = await RestartHooksStore(hass).async_load()
        except Exception:  # noqa: BLE001 - unreadable store means store-side miss
            return False
        return marker is not None and any(
            _backs_issue(hass, key, self.issue_id)
            for key in marker.outstanding
        )

    async def _clear_hook_failure(self) -> bool:
        """Remove the issue's failure from runtime and store. True if removed.

        Ordering goes through the lifecycle lock like every other Store
        write (S1); the write itself goes through _write_marker so a
        removal racing the confirm still wins.
        """
        hass = self.hass
        cleared = False
        new_marker = None
        async with _owner_locked(hass, SAVE_DRAIN_TIMEOUT):
            for entry in hass.config_entries.async_entries(DOMAIN):
                outstanding = getattr(
                    getattr(entry, "runtime_data", None), "outstanding", None
                )
                if not isinstance(outstanding, dict):
                    continue
                for key in [
                    key
                    for key in outstanding
                    if _backs_issue(hass, key, self.issue_id)
                ]:
                    outstanding.pop(key, None)
                    cleared = True
            try:
                marker = await RestartHooksStore(hass).async_load()
            except Exception:  # noqa: BLE001 - unreadable store, runtime only
                marker = None
            if marker is not None:
                remaining = {
                    key: value
                    for key, value in marker.outstanding.items()
                    if not _backs_issue(hass, key, self.issue_id)
                }
                if len(remaining) != len(marker.outstanding):
                    new_marker = replace(marker, outstanding=remaining)
                    cleared = True
        if new_marker is not None:
            await _write_marker(hass, RestartHooksStore(hass), new_marker)
        if cleared:
            ir.async_delete_issue(hass, DOMAIN, self.issue_id)
        return cleared

    async def _async_show_confirm(self) -> RepairsFlowResult:
        """Show the confirm step, with the issue's placeholders when known."""
        placeholders = None
        if issue := ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id):
            placeholders = issue.translation_placeholders
        return self.async_show_form(
            step_id="confirm",
            data_schema=probatio.Schema({}),
            description_placeholders=placeholders,
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None  # noqa: ARG002 - init always shows confirm
    ) -> RepairsFlowResult:
        """Handle the first step of the fix flow."""
        if not await self._backed_by_failure():
            # Already cleared (e.g. by a successful run): drop the stale
            # issue instead of confirming a no-op.
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="already_fixed")
        return await self._async_show_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Handle the confirm step of the fix flow."""
        if user_input is None:
            return await self._async_show_confirm()
        if await self._clear_hook_failure():
            return self.async_create_entry(data={})
        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
        return self.async_abort(reason="already_fixed")
