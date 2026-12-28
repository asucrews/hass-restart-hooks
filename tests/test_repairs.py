"""Fix-flow tests: clearing a hook-failure warning (D20, V7)."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.restart_hooks import (
    _SESSION_DATA,
    _owner,
    _shutdown_marker,
    _store_save,
)
from custom_components.restart_hooks.const import (
    CONF_POST_SCRIPTS,
    CONF_PRE_SCRIPTS,
    DOMAIN,
)
from custom_components.restart_hooks.store import RestartHooksStore, ShutdownMarker


async def _setup_entry(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    marker: ShutdownMarker | None = None,
) -> MockConfigEntry:
    if marker is not None:
        await RestartHooksStore(hass).async_save(marker)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _await_startup_task(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Wait for the entry's startup background task, if any."""
    await hass.async_block_till_done()
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()


def _failure(script: str, error: str = "timeout") -> dict[str, Any]:
    return {
        "script": script,
        "status": "timeout",
        "error": error,
        "at": "2026-01-01T00:00:00+00:00",
    }


async def _seed_failure(hass: HomeAssistant) -> tuple[MockConfigEntry, str]:
    """Seed one pre+post failure for a registry-only script and start up."""
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    marker = ShutdownMarker(
        phase="clean",
        at="2026-01-01T00:00:00+00:00",
        version="2026.10.4",
        boot_timestamp="boot-1",
        outstanding={
            f"pre:{ref}": _failure("script.cleanup"),
            f"post:{ref}": _failure("script.cleanup"),
        },
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await hass.async_start()
    await _await_startup_task(hass, entry)
    assert (DOMAIN, f"pre_{ref}") in ir.async_get(hass).issues
    assert (DOMAIN, f"post_{ref}") in ir.async_get(hass).issues
    return entry, ref


async def _flow_manager(hass: HomeAssistant):
    assert await async_setup_component(hass, "repairs", {})
    await hass.async_block_till_done()
    return hass.data["repairs"]["flow_manager"]


async def test_fix_flow_clears_failure_and_issue(hass: HomeAssistant) -> None:
    """V7: confirming clears the hook's stored failure and drops the issue."""
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "confirm"

    result = await asyncio.wait_for(
        manager.async_configure(result["flow_id"], {}), 30
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY

    assert f"pre:{ref}" not in entry.runtime_data.outstanding
    # The post failure for the same script is untouched.
    assert f"post:{ref}" in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" not in stored.outstanding
    assert f"post:{ref}" in stored.outstanding
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


async def test_fix_flow_missing_entry_aborts(hass: HomeAssistant) -> None:
    """V7: when the failure is already gone the flow aborts, not errors."""
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    # The failure gets cleared elsewhere (e.g. a successful run) while the
    # issue still exists: drop it from runtime and store directly.
    entry.runtime_data.outstanding.pop(f"pre:{ref}")
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    stored.outstanding.pop(f"pre:{ref}")
    await RestartHooksStore(hass).async_save(stored)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_fixed"
    # The stale issue is cleaned up as part of the abort.
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


async def test_fix_flow_keeps_newer_failure_same_key(
    hass: HomeAssistant,
) -> None:
    """A re-failure during the confirm is kept, never wiped.

    The flow captured the old instance at init; a newer instance of the
    same hook (different ``at``) landing before the confirm must keep its
    failure and its issue: abort ``failed_again``, no disk write.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    new_at = "2026-02-02T00:00:00+00:00"
    owner = _owner(hass)
    await owner.lock.acquire()
    flow = asyncio.ensure_future(manager.async_configure(result["flow_id"], {}))
    try:
        await asyncio.sleep(0.05)  # flow queues at the first hold
        # Same hook fails again: newer instance, persisted at once.
        new_val = {**_failure("script.cleanup"), "at": new_at}
        entry.runtime_data.outstanding[f"pre:{ref}"] = new_val
        data = entry.runtime_data
        save = asyncio.ensure_future(
            _store_save(
                hass,
                data.store,
                _shutdown_marker(
                    "running", dt_util.utcnow(), [], [],
                    dict(data.outstanding), None,
                ),
            )
        )
        await asyncio.sleep(0.05)  # save queues at the gate behind the flow
    finally:
        owner.lock.release()
    flow_result = await asyncio.wait_for(flow, 30)
    await save

    assert flow_result["type"] is data_entry_flow.FlowResultType.ABORT
    assert flow_result["reason"] == "failed_again"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert entry.runtime_data.outstanding[f"pre:{ref}"]["at"] == new_at
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.outstanding[f"pre:{ref}"]["at"] == new_at


async def test_fix_flow_save_failure_keeps_warning(
    hass: HomeAssistant,
) -> None:
    """A failing Store write aborts instead of reporting a false clear.

    Runtime is restored, the issue stays, and the disk still holds the
    failure for the retry.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    async def boom(self, marker):  # noqa: ANN001, ANN202, ARG001, ARG002
        raise OSError("disk full (test)")

    with patch.object(RestartHooksStore, "async_save", boom):
        result = await asyncio.wait_for(
            manager.async_configure(result["flow_id"], {}), 30
        )
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "store_error"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert f"pre:{ref}" in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" in stored.outstanding


async def test_fix_flow_load_failure_keeps_warning(
    hass: HomeAssistant,
) -> None:
    """An unreadable Store aborts instead of reporting a false clear."""
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    orig_load = RestartHooksStore.async_load

    async def boom(self):  # noqa: ANN001, ANN202, ARG001
        raise OSError("read error (test)")

    with patch.object(RestartHooksStore, "async_load", boom):
        result = await asyncio.wait_for(
            manager.async_configure(result["flow_id"], {}), 30
        )
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "store_error"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert f"pre:{ref}" in entry.runtime_data.outstanding
    stored = await orig_load(RestartHooksStore(hass))
    assert stored is not None
    assert f"pre:{ref}" in stored.outstanding


async def test_fix_flow_refailure_during_save_keeps_issue(
    hass: HomeAssistant,
) -> None:
    """A re-failure landing between load and save is never wiped.

    The re-failure is reconciled into live (rebind) during the flow's
    phase-2 load; its tracked save lands after the flow's save. The
    phase-2 live re-check must see the newer instance and abort
    failed_again with the issue kept, on both disk and runtime.
    """
    from custom_components.restart_hooks.issues import reconcile_outstanding

    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    key = f"pre:{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    orig_load = RestartHooksStore.async_load
    injected = False

    async def load_then_refail(self):  # noqa: ANN001, ANN202, ARG001
        nonlocal injected
        marker = await orig_load(self)
        if not injected:
            injected = True
            data = entry.runtime_data
            # Real writer path: reconcile rebinds the live map, then a
            # tracked save (which queues behind the locks the flow holds
            # and lands after the flow's save).
            data.outstanding = reconcile_outstanding(
                data.outstanding,
                "pre",
                [ref],
                [
                    {
                        "script": "script.cleanup",
                        "status": "error",
                        "error": "refailure during confirm",
                    }
                ],
            )
            hass.async_create_task(
                _store_save(
                    hass,
                    data.store,
                    _shutdown_marker(
                        "running", dt_util.utcnow(), [], [],
                        dict(data.outstanding), None,
                    ),
                )
            )
        return marker

    with patch.object(RestartHooksStore, "async_load", load_then_refail):
        result = await asyncio.wait_for(
            manager.async_configure(result["flow_id"], {}), 30
        )
    await asyncio.sleep(0.5)
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "failed_again"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    live_at = entry.runtime_data.outstanding[key]["at"]
    assert live_at != "2026-01-01T00:00:00+00:00"
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.outstanding[key]["at"] == live_at


async def test_fix_flow_disk_newer_keeps_issue(
    hass: HomeAssistant,
) -> None:
    """A disk-newer failed_again keeps the issue (no delete on that path).

    Live holds the opened instance (popped), the disk holds a newer one:
    the flow must abort failed_again with the issue kept. The popped old
    instance is restored to live (nothing newer lives there to keep).
    """
    from dataclasses import replace as _replace

    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    key = f"pre:{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    data = entry.runtime_data
    old_at = data.outstanding[key]["at"]
    new_at = "2026-02-02T00:00:00+00:00"
    marker = await RestartHooksStore(hass).async_load()
    assert marker is not None
    newer = dict(marker.outstanding)
    newer[key] = {**_failure("script.cleanup"), "at": new_at}
    await RestartHooksStore(hass).async_save(
        _replace(marker, outstanding=newer)
    )

    result = await asyncio.wait_for(
        manager.async_configure(result["flow_id"], {}), 30
    )
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "failed_again"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert data.outstanding[key]["at"] == old_at
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.outstanding[key]["at"] == new_at


async def test_fix_flow_race_with_concurrent_save(hass: HomeAssistant) -> None:
    """Item 1: a save racing the confirm neither resurrects nor loses.

    The concurrent save carries a failure the flow must keep; the flow
    must still remove its own key instead of writing a stale copy over
    the landed save.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    owner = _owner(hass)
    await owner.lock.acquire()
    try:
        flow = asyncio.ensure_future(
            manager.async_configure(result["flow_id"], {})
        )
        await asyncio.sleep(0.1)
        data = entry.runtime_data
        raced = dict(
            data.outstanding, **{f"post:{ref}-extra": _failure("script.new")}
        )
        save = asyncio.ensure_future(
            _store_save(
                hass,
                data.store,
                _shutdown_marker(
                    "clean", dt_util.utcnow(), [], [], raced, None
                ),
            )
        )
        await asyncio.sleep(0.1)
    finally:
        owner.lock.release()
    flow_result = await asyncio.wait_for(flow, 60)
    await save

    assert flow_result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert f"pre:{ref}" not in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" not in stored.outstanding
    assert f"post:{ref}" in stored.outstanding
    assert f"post:{ref}-extra" in stored.outstanding
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


async def test_fix_flow_clears_session_record_after_unload(
    hass: HomeAssistant,
) -> None:
    """Item 2: unload → Fix → re-setup does not resurrect the failure.

    The session record outlives the unload; if the clear only pops the
    entry's runtime data, the re-setup reuses the stale record and the
    warning comes back.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    result = await asyncio.wait_for(
        manager.async_configure(result["flow_id"], {}), 30
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY

    record = hass.data.get(DOMAIN)
    assert f"pre:{ref}" not in record[_SESSION_DATA].outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" not in stored.outstanding

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert f"pre:{ref}" not in entry.runtime_data.outstanding
    assert f"post:{ref}" in entry.runtime_data.outstanding
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


def test_hook_issue_strings_render_context() -> None:
    """Item 3: titles and confirm steps name the script, error and timing."""
    root = Path(__file__).parent.parent / "custom_components" / "restart_hooks"
    for name in ("strings.json", "translations/en.json"):
        issues = json.loads((root / name).read_text())["issues"]
        for key in ("pre_hook_failed", "post_hook_failed"):
            assert "{script}" in issues[key]["title"]
            confirm = issues[key]["fix_flow"]["step"]["confirm"]["description"]
            for placeholder in ("{script}", "{error}", "{when}"):
                assert placeholder in confirm, (name, key, placeholder)
            assert "successful run" in confirm, (name, key)


async def test_fix_flow_busy_restores_popped_failure(
    hass: HomeAssistant,
) -> None:
    """Item 2: a busy abort after the pop leaves everything intact.

    The failure is restored to runtime, so the disk, the kept issue and
    a later save built from runtime still report it; a retry then
    converges.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    owner = _owner(hass)
    stuck = asyncio.ensure_future(asyncio.sleep(60))
    owner.inflight_writes.add(stuck)
    flow = asyncio.ensure_future(manager.async_configure(result["flow_id"], {}))
    await asyncio.sleep(0.2)  # flow pops, then waits out the drain
    await owner.lock.acquire()  # held through the flow's second hold
    try:
        result = await asyncio.wait_for(flow, 30)
    finally:
        owner.lock.release()
        stuck.cancel()
        owner.inflight_writes.discard(stuck)
        with suppress(asyncio.CancelledError):
            await stuck

    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "busy"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert f"pre:{ref}" in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" in stored.outstanding

    # A later save built from runtime keeps the failure.
    data = entry.runtime_data
    await _store_save(
        hass,
        data.store,
        _shutdown_marker(
            "clean", dt_util.utcnow(), [], [], dict(data.outstanding), None
        ),
    )
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" in stored.outstanding

    # A retry now converges.
    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM
    result = await asyncio.wait_for(
        manager.async_configure(result["flow_id"], {}), 30
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert f"pre:{ref}" not in entry.runtime_data.outstanding
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


async def test_fix_flow_cancel_during_drain_restores_pop(
    hass: HomeAssistant,
) -> None:
    """Cancelling the confirm mid-drain loses nothing.

    The pop is restored, the issue stays, the disk is untouched, and a
    later save built from runtime keeps the failure.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    owner = _owner(hass)
    stuck = asyncio.ensure_future(asyncio.sleep(60))
    owner.inflight_writes.add(stuck)
    flow = asyncio.ensure_future(manager.async_configure(result["flow_id"], {}))
    try:
        for _ in range(100):
            if f"pre:{ref}" not in entry.runtime_data.outstanding:
                break
            await asyncio.sleep(0.05)
        assert f"pre:{ref}" not in entry.runtime_data.outstanding
        flow.cancel()
        with suppress(asyncio.CancelledError):
            await flow
    finally:
        stuck.cancel()
        owner.inflight_writes.discard(stuck)
        with suppress(asyncio.CancelledError):
            await stuck

    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert f"pre:{ref}" in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" in stored.outstanding
    data = entry.runtime_data
    await _store_save(
        hass,
        data.store,
        _shutdown_marker(
            "running", dt_util.utcnow(), [], [], dict(data.outstanding), None
        ),
    )
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" in stored.outstanding


async def test_fix_flow_busy_does_not_resurrect_succeeded_hook(
    hass: HomeAssistant,
) -> None:
    """A success recorded during the confirm stays cleared.

    The success path rebinds data.outstanding to a new map without the
    key; the busy restore must skip the stale map instead of putting the
    popped failure back. A retry then finds nothing and drops the issue.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    owner = _owner(hass)
    stuck = asyncio.ensure_future(asyncio.sleep(60))
    owner.inflight_writes.add(stuck)
    flow = asyncio.ensure_future(manager.async_configure(result["flow_id"], {}))
    try:
        for _ in range(100):
            if f"pre:{ref}" not in entry.runtime_data.outstanding:
                break
            await asyncio.sleep(0.05)
        assert f"pre:{ref}" not in entry.runtime_data.outstanding
        # The hook succeeds while the confirm drains: rebind without the
        # key (as reconcile does) and persist at once.
        data = entry.runtime_data
        data.outstanding = {
            key: value
            for key, value in data.outstanding.items()
            if key != f"pre:{ref}"
        }
        await _store_save(
            hass,
            data.store,
            _shutdown_marker(
                "running", dt_util.utcnow(), [], [], dict(data.outstanding),
                None,
            ),
        )
        await owner.lock.acquire()
        result = await asyncio.wait_for(flow, 30)
    finally:
        if owner.lock.locked():
            owner.lock.release()
        stuck.cancel()
        owner.inflight_writes.discard(stuck)
        with suppress(asyncio.CancelledError):
            await stuck

    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "busy"
    assert f"pre:{ref}" not in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" not in stored.outstanding

    # Nothing backs the issue any more: a retry drops it.
    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_fixed"
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


async def test_fix_flow_busy_when_lock_held(hass: HomeAssistant) -> None:
    """Item 4: a held lifecycle lock aborts the confirm instead of racing.

    The issue and the failure are kept so the user can retry once the
    lock is free.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    owner = _owner(hass)
    await owner.lock.acquire()
    try:
        result = await asyncio.wait_for(
            manager.async_configure(result["flow_id"], {}), 30
        )
    finally:
        owner.lock.release()

    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "busy"
    assert (DOMAIN, issue_id) in ir.async_get(hass).issues
    assert f"pre:{ref}" in entry.runtime_data.outstanding


async def test_fix_flow_window_between_load_and_save(hass: HomeAssistant) -> None:
    """A save landing between the flow's load and save must not be lost.

    A is a pre-pop save held back so the drain waits for it; W is a
    post-pop save (clean, with a new failure) released while the flow is
    between load and save. Without write_lock the flow saves a stale
    copy over W (disk ends without the new failure); with it the flow
    loads after W and has nothing stale to write.
    """
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    data = entry.runtime_data
    gates = {"running": asyncio.Event(), "clean": asyncio.Event()}
    landed = asyncio.Event()
    orig_save = RestartHooksStore.async_save

    async def save(self, marker):
        if self is data.store:
            await gates[marker.phase].wait()
            await orig_save(self, marker)
            if marker.phase == "clean":
                landed.set()
        else:
            # The flow's own write: wait until W has landed, forcing the
            # stale-read order on code without write_lock.
            await landed.wait()
            await orig_save(self, marker)

    def dispatch(phase, outstanding):
        return asyncio.ensure_future(
            _store_save(
                hass,
                data.store,
                _shutdown_marker(
                    phase, dt_util.utcnow(), [], [], outstanding, None
                ),
            )
        )

    with patch.object(RestartHooksStore, "async_save", save):
        dispatch("running", dict(data.outstanding))
        await asyncio.sleep(0.05)
        flow = asyncio.ensure_future(
            manager.async_configure(result["flow_id"], {})
        )
        # The pop happens in the flow's first lock hold, synchronously
        # followed by the drain snapshot: once the pop is visible, the
        # snapshot is taken and W (dispatched next) is not part of it.
        for _ in range(100):
            if f"pre:{ref}" not in entry.runtime_data.outstanding:
                break
            await asyncio.sleep(0.05)
        dispatch(
            "clean",
            {
                f"post:{ref}": _failure("script.cleanup"),
                "post:new": _failure("script.new"),
            },
        )
        await asyncio.sleep(0.3)
        gates["running"].set()
        await asyncio.sleep(0.3)
        gates["clean"].set()
        flow_result = await asyncio.wait_for(flow, 30)

    assert flow_result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == "clean"
    assert f"pre:{ref}" not in stored.outstanding
    assert f"post:{ref}" in stored.outstanding
    assert "post:new" in stored.outstanding
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues


async def test_fix_flow_serialized_with_save(hass: HomeAssistant) -> None:
    """V7: confirming while a Store save holds the lock waits for it."""
    entry, ref = await _seed_failure(hass)
    issue_id = f"pre_{ref}"
    manager = await _flow_manager(hass)

    result = await manager.async_init(DOMAIN, context={"issue_id": issue_id})
    assert result["type"] is data_entry_flow.FlowResultType.FORM

    owner = _owner(hass)
    await owner.lock.acquire()
    try:
        task = asyncio.ensure_future(
            manager.async_configure(result["flow_id"], {})
        )
        await asyncio.sleep(0.5)
        assert not task.done()
    finally:
        owner.lock.release()
    result = await asyncio.wait_for(task, 30)
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert f"pre:{ref}" not in entry.runtime_data.outstanding
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert f"pre:{ref}" not in stored.outstanding
    assert (DOMAIN, issue_id) not in ir.async_get(hass).issues
