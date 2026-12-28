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


def _restore_popped(
    popped: list[tuple[RestartHooksData, dict[str, Any], str, Any]],
) -> None:
    """Put back failures popped for a confirm that did not go through.

    A busy abort must leave runtime exactly as it found it: a later save
    built from runtime would otherwise drop a failure the disk (and the
    kept issue) still reports. Two guards keep the restore from
    resurrecting a newer outcome recorded while the confirm was open:

    - success, failure, prune and migration updates all rebind
      ``data.outstanding`` to a new map (reconcile/prune return new
      dicts); only this flow ever pops in place. If the live map is no
      longer the one popped from, a newer outcome already replaced it and
      the restore is skipped.
    - setdefault never clobbers a re-failure recorded after the pop.

    Known narrow case: an unrelated hook's outcome during the confirm
    rebinds the map (still without this key), so the restore is skipped
    even though nothing newer superseded this key. Runtime and the next
    save then agree the failure is gone while the disk still holds it;
    that save drops it from disk too, and the kept issue invites a retry
    that finds nothing backing it and cleans up (already_fixed). A
    restart converges as well, since integration issues do not persist.
    Per-key restore would need outcome tracking on every writer path;
    the whole-map check plus this convergence is the simpler rule.
    """
    for data, live, key, value in popped:
        if data.outstanding is live:
            live.setdefault(key, value)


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
        self._instance_at: str | None = None

    def _is_same_instance(self, value: Any) -> bool:
        """Whether a failure value is the instance this flow was opened for.

        Instances are told apart by their ``at`` timestamp. A flow opened
        without a determinable instance (None) matches anything, preserving
        the old key-only behavior.
        """
        if self._instance_at is None:
            return True
        at = value.get("at") if isinstance(value, dict) else None
        return at == self._instance_at

    async def _capture_instance(self) -> None:
        """Record the ``at`` of the failure this flow was opened for.

        Read live first, then the stored marker, then the issue's own
        ``when`` placeholder. A hook that fails again between this capture
        and the confirm carries a different ``at`` and is kept, not wiped.
        """
        hass = self.hass
        for data in _live_data_objects(hass):
            for key, value in data.outstanding.items():
                if _backs_issue(hass, key, self.issue_id):
                    at = value.get("at") if isinstance(value, dict) else None
                    self._instance_at = at if isinstance(at, str) else None
                    return
        try:
            marker = await RestartHooksStore(hass).async_load()
        except Exception:  # noqa: BLE001 - fall back to placeholders
            marker = None
        if marker is not None:
            for key, value in marker.outstanding.items():
                if _backs_issue(hass, key, self.issue_id):
                    at = value.get("at") if isinstance(value, dict) else None
                    self._instance_at = at if isinstance(at, str) else None
                    return
        issue = ir.async_get(hass).async_get_issue(DOMAIN, self.issue_id)
        placeholders = issue.translation_placeholders if issue else None
        when = (placeholders or {}).get("when")
        self._instance_at = when if isinstance(when, str) and when != "unknown" else None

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
        nothing backed the issue any more, "failed_again" when the hook
        failed again after this flow opened (the newer instance and its
        issue are kept), or "busy" when the lifecycle lock was held and
        the confirm should be retried. Clearing is instance-checked: only
        the failure instance captured at flow init (by its ``at``
        timestamp) is removed; a newer instance is never wiped.
        Ordered against concurrent Store saves in two halves:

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
        popped: list[tuple[RestartHooksData, dict[str, Any], str, Any]] = []
        # Only a confirmed save commits: every other exit — busy, failed
        # again, already fixed, removal, Store error, or cancellation at
        # any await — restores the popped keys so runtime, disk and the
        # kept issue agree again.
        committed = False
        try:
            status = await self._clear_inner(store, popped)
            committed = status == "cleared"
        finally:
            if not committed:
                _restore_popped(popped)
        return status

    async def _clear_inner(
        self,
        store: RestartHooksStore,
        popped: list[tuple[RestartHooksData, dict[str, Any], str, Any]],
    ) -> str:
        """Pop, drain, load, modify, save. See _clear_hook_failure."""
        hass = self.hass
        cleared = False
        newer = False
        async with _owner_locked(hass, SAVE_DRAIN_TIMEOUT) as (_held, locked):
            if not locked:
                # The lifecycle is busy (startup or shutdown in progress):
                # abort and let the user retry rather than race it.
                return "busy"
            for data in _live_data_objects(hass):
                live = data.outstanding
                for key, value in [
                    (key, value)
                    for key, value in live.items()
                    if _backs_issue(hass, key, self.issue_id)
                ]:
                    if not self._is_same_instance(value):
                        # The hook failed again after this flow opened: a
                        # newer instance is live. Leave it alone.
                        newer = True
                        continue
                    popped.append((data, live, key, live.pop(key)))
                    cleared = True
        owner = _owner(hass)
        pending = [
            task for task in list(owner.inflight_writes) if not task.done()
        ]
        if pending:
            _done, not_done = await asyncio.wait(
                set(pending), timeout=SAVE_DRAIN_TIMEOUT
            )
            if not_done:
                # A save is still in flight after a bounded wait: abort
                # rather than load past it. The outer finally restores the
                # pop and the kept issue invites a retry.
                return "busy"
        async with _owner_locked(hass, SAVE_DRAIN_TIMEOUT) as (owner, locked):
            if not locked:
                # The outer finally restores the pop so runtime, disk and
                # the kept issue agree, and a retry converges.
                return "busy"
            if _owner(hass) is not owner or owner.removed:
                # Removal won: it already dropped the issues, and any
                # later write self-cleans.
                return "already_fixed"
            if newer:
                # Phase 1 already saw a newer instance live: its own save
                # persists it, so the disk pass has nothing to do. Keep
                # the issue and let the retry converge.
                return "failed_again"
            try:
                await asyncio.wait_for(
                    owner.write_lock.acquire(), SAVE_DRAIN_TIMEOUT
                )
            except TimeoutError:
                return "busy"
            try:
                generation = owner.generation
                try:
                    marker = await store.async_load()
                except Exception:  # noqa: BLE001 - unreadable store
                    LOG.warning(
                        "Restart Hooks: could not load the stored marker; "
                        "keeping the warning",
                        exc_info=True,
                    )
                    return "store_error"
                if marker is not None:
                    remaining = {}
                    for key, value in marker.outstanding.items():
                        if not _backs_issue(hass, key, self.issue_id):
                            remaining[key] = value
                            continue
                        if not self._is_same_instance(value):
                            # Same newer failure on disk: keep it and the
                            # issue, even if the live copy was cleared.
                            newer = True
                            remaining[key] = value
                            continue
                        cleared = True
                    if len(remaining) != len(marker.outstanding):
                        new_marker = replace(marker, outstanding=remaining)
                        try:
                            await store.async_save(new_marker)
                        except Exception:  # noqa: BLE001 - keep warning on write failure
                            LOG.warning(
                                "Restart Hooks: could not save the marker; "
                                "keeping the warning",
                                exc_info=True,
                            )
                            return "store_error"
                if owner.removed:
                    # Removal landed during the write: drop what was just
                    # written so nothing survives removal (P5).
                    with suppress(Exception):
                        await store.async_remove()
                    return "already_fixed"
                if _owner(hass) is not owner or owner.generation != generation:
                    return "already_fixed"
                # Re-check live under the same hold, after the save: a
                # re-failure reconciled into live after the pop (its save
                # lands after ours, superset) must keep its issue. No
                # awaits from here to the delete, so nothing can
                # interleave between the check and the delete.
                for data in _live_data_objects(hass):
                    for key, value in data.outstanding.items():
                        if _backs_issue(
                            hass, key, self.issue_id
                        ) and not self._is_same_instance(value):
                            return "failed_again"
                if newer:
                    # Disk (or phase 1) holds a newer instance: keep it
                    # and its issue. The delete below runs only on the
                    # path that returns cleared.
                    return "failed_again"
                if cleared:
                    ir.async_delete_issue(hass, DOMAIN, self.issue_id)
            finally:
                owner.write_lock.release()
        if newer:
            # A newer failure for the same hook is live or stored: keep it
            # and its issue. The popped old instance stays out (setdefault
            # would skip it anyway while the new one is present).
            return "failed_again"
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
        await self._capture_instance()
        return await self._async_show_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Handle the confirm step of the fix flow."""
        if user_input is None:
            return await self._async_show_confirm()
        status = await self._clear_hook_failure()
        if status == "cleared":
            # The issue was already deleted under the phase-2 lock hold,
            # atomically with the live re-check above.
            return self.async_create_entry(data={})
        if status == "busy":
            # Keep the issue so the user can retry once the lifecycle
            # lock is free.
            return self.async_abort(reason="busy")
        if status == "failed_again":
            # The hook failed again while confirming: the newer failure
            # and its issue stay.
            return self.async_abort(reason="failed_again")
        if status == "store_error":
            # The stored marker could not be read or updated: the popped
            # failure was restored and the issue stays for a retry.
            return self.async_abort(reason="store_error")
        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
        return self.async_abort(reason="already_fixed")
