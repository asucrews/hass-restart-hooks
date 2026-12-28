"""Repair flows that clear a hook-failure warning (D20)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import replace
from typing import Any

import probatio
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from . import _SESSION_DATA, RestartHooksData, _owner, _owner_locked
from .const import DOMAIN, SAVE_DRAIN_TIMEOUT
from .issues import hook_issue_id
from .store import RestartHooksStore

LOG = logging.getLogger(__name__)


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


def _restore_popped(popped: list[tuple[RestartHooksData, str, Any]]) -> None:
    """Put back failures popped for a confirm that did not go through.

    A busy abort must leave runtime exactly as it found it: a later save
    built from runtime would otherwise drop a failure the disk (and the
    kept issue) still reports. setdefault keeps a newer concurrent value.
    """
    for data, key, value in popped:
        data.outstanding.setdefault(key, value)


def _live_data_objects(hass: HomeAssistant) -> list[RestartHooksData]:
    """Every runtime-data object that can hold outstanding failures.

    Entry reloads share one session record, but an unloaded entry's
    runtime_data may be gone while the session record still holds the
    failure: the clear must pop from both, or a re-setup resurrects the
    failure and its warning.
    """
    seen: set[int] = set()
    datas: list[RestartHooksData] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = getattr(entry, "runtime_data", None)
        if isinstance(data, RestartHooksData) and id(data) not in seen:
            seen.add(id(data))
            datas.append(data)
    record = hass.data.get(DOMAIN)
    if isinstance(record, dict):
        data = record.get(_SESSION_DATA)
        if isinstance(data, RestartHooksData) and id(data) not in seen:
            seen.add(id(data))
            datas.append(data)
    return datas


class ClearHookWarningFlow(RepairsFlow):
    """Confirm once, then clear one hook failure warning."""

    def __init__(self, issue_id: str) -> None:
        """Initialize."""
        self._issue_id = issue_id

    async def _backed_by_failure(self) -> bool:
        """Whether the issue's failure is still outstanding (runtime or store)."""
        hass = self.hass
        for data in _live_data_objects(hass):
            if any(
                _backs_issue(hass, key, self.issue_id)
                for key in data.outstanding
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

    async def _clear_hook_failure(self) -> str:
        """Remove the issue's failure from runtime and store.

        Returns "cleared" when the failure is gone, "already_fixed" when
        nothing backed the issue any more, or "busy" when the lifecycle
        lock was held and the confirm should be retried. Ordered against
        concurrent Store saves in two halves:

        1. Pop the key from every live copy, then drain in-flight writes
           WITHOUT holding the lock: a queued write needs the lock for
           its gate to land, so holding the lock across the drain would
           starve exactly the writes being waited for. Afterwards every
           save dispatched before the pop has landed — a pre-pop snapshot
           can no longer surface after the flow's save.
        2. Load, modify and save atomically under the lifecycle lock plus
           write_lock (always in that order, never the reverse), with a
           direct Store write: a tracked task would gate-wait on the lock
           this holds. No post-pop save can land between the load and the
           save. The removed/generation guards mirror _write_marker,
           including self-cleanup when removal won the race.
        """
        hass = self.hass
        store = RestartHooksStore(hass)
        cleared = False
        popped: list[tuple[RestartHooksData, str, Any]] = []
        async with _owner_locked(hass, SAVE_DRAIN_TIMEOUT) as (_held, locked):
            if not locked:
                # The lifecycle is busy (startup or shutdown in progress):
                # abort and let the user retry rather than race it.
                return "busy"
            for data in _live_data_objects(hass):
                for key in [
                    key
                    for key in data.outstanding
                    if _backs_issue(hass, key, self.issue_id)
                ]:
                    popped.append((data, key, data.outstanding.pop(key)))
                    cleared = True
        owner = _owner(hass)
        pending = [
            task for task in list(owner.inflight_writes) if not task.done()
        ]
        if pending:
            await asyncio.wait(set(pending), timeout=SAVE_DRAIN_TIMEOUT)
        async with _owner_locked(hass, SAVE_DRAIN_TIMEOUT) as (owner, locked):
            if not locked:
                # The runtime pop already happened, but the disk still
                # holds the failure: restore the pop so runtime, disk and
                # the kept issue agree, and a retry converges.
                _restore_popped(popped)
                return "busy"
            if _owner(hass) is not owner or owner.removed:
                # Removal won: it already dropped the issues, and any
                # later write self-cleans.
                return "already_fixed"
            try:
                await asyncio.wait_for(
                    owner.write_lock.acquire(), SAVE_DRAIN_TIMEOUT
                )
            except TimeoutError:
                _restore_popped(popped)
                return "busy"
            try:
                generation = owner.generation
                try:
                    marker = await store.async_load()
                except Exception:  # noqa: BLE001 - unreadable store, runtime only
                    marker = None
                if marker is not None:
                    remaining = {
                        key: value
                        for key, value in marker.outstanding.items()
                        if not _backs_issue(hass, key, self.issue_id)
                    }
                    if len(remaining) != len(marker.outstanding):
                        cleared = True
                        new_marker = replace(marker, outstanding=remaining)
                        try:
                            await store.async_save(new_marker)
                        except Exception:  # noqa: BLE001 - best effort
                            LOG.exception(
                                "Restart Hooks: could not save marker"
                            )
                if owner.removed:
                    # Removal landed during the write: drop what was just
                    # written so nothing survives removal (P5).
                    with suppress(Exception):
                        await store.async_remove()
                    return "already_fixed"
                if _owner(hass) is not owner or owner.generation != generation:
                    return "already_fixed"
            finally:
                owner.write_lock.release()
        if cleared:
            return "cleared"
        return "already_fixed"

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
        status = await self._clear_hook_failure()
        if status == "cleared":
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_create_entry(data={})
        if status == "busy":
            # Keep the issue so the user can retry once the lifecycle
            # lock is free.
            return self.async_abort(reason="busy")
        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
        return self.async_abort(reason="already_fixed")
