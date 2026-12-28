"""Restart Hooks integration: run scripts around restarts."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    Event,
    HassJob,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    CONF_POST_SCRIPTS,
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DEFAULT_PRE_HOOK_TIMEOUT,
    DEFAULT_PRE_TOTAL_TIMEOUT,
    HOOK_TURN_OFF_WAIT,
    JOB_CLEANUP_WAIT,
    JOB_HOOK_BUDGET,
    MAX_PRE_HOOK_TIMEOUT,
    MAX_PRE_TOTAL_TIMEOUT,
    PHASE_CLEAN,
    PHASE_RUNNING,
    PLATFORMS,
    SAVE_DRAIN_TIMEOUT,
    STARTUP_CANCEL_WAIT,
)
from .const import DOMAIN as DOMAIN
from .issues import drop_hook_failure, reconcile_outstanding
from .runner import (
    STATUS_NO_CONFIRMATION,
    STATUS_TIMEOUT,
    _async_turn_off_hook,
    _resolve_hook,
    async_run_hooks,
    check_hook_dispatch,
)
from .startup import (
    _listen_once,
    async_schedule_startup,
    determine_reason,
)
from .store import RestartHooksStore, ShutdownMarker

LOG = logging.getLogger(__name__)

# Set once per HA session when the startup sequence (reason, event, post
# hooks) has run. Entry reloads reuse the session record instead of running
# the sequence again.
_SESSION_STARTUP_DONE = "startup_done"
_SESSION_DATA = "data"
# Hooks of the post run that already completed this session, so a reload
# that reschedules interrupted startup work never re-runs them (B4).
_SESSION_POST_DONE = "post_completed"
# Whether the restart_hooks_started event already fired this session.
_SESSION_EVENT_FIRED = "startup_event_fired"


@dataclass
class _LifecycleOwner:
    """Hass-level owner for shutdown-time records (S1).

    Outlives entry reloads: the pending shutdown run and the FINAL_WRITE
    listener with its remover live here, never in per-entry unload hooks,
    so a reload at any point during shutdown reuses them instead of adding
    a second listener (P4). ``removed`` and ``generation`` guard Store
    writes: after the entry is removed nothing may save, and removal waits
    for in-flight inner writes (including the executor write) before
    unlinking (P5).
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Serializes actual disk writes (Store.async_save) against the fix
    # flow's load → modify → save, so a save landing between the flow's
    # load and save can neither clobber the flow nor be clobbered by it.
    # Lock order is always lifecycle lock → write_lock, never the reverse:
    # _write_marker takes them sequentially (gate released before the
    # save), never nested.
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Set while the Stage 1 shutdown job runs its bounded pre-hook run, so
    # a second overlapping stop awaits the same run instead of starting
    # another one (B2). Also the integration's own "a shutdown is in
    # progress" flag for the startup side (B1): set before any await in the
    # shutdown job. Cleared when the job is cancelled, so a cancelled stop
    # cannot disarm later shutdowns; completed runs keep it set.
    shutdown_future: asyncio.Future[None] | None = None
    # The pending FINAL_WRITE clean-marker write (F3): whether the listener
    # is registered, and its remover. Survives reloads until FINAL_WRITE
    # runs or the entry is explicitly removed.
    final_write_pending: bool = False
    final_write_remove: Callable[[], None] | None = None
    # Inner Store writes currently in flight: never cancelled, always
    # waited for (bounded) on removal, and self-cleaning after removal.
    inflight_writes: set[asyncio.Task[None]] = field(default_factory=set)
    # Set on removal; the generation is bumped so a stale in-flight write
    # can tell it belongs to a removed session and must bail out.
    removed: bool = False
    generation: int = 0
    # Set while async_remove_entry runs. A fresh setup during the removal
    # (or while old-generation writes are still in flight) raises
    # ConfigEntryNotReady so HA retries after the removal settled (R2).
    # Reloads of the same entry bypass the gate: they reuse this owner.
    removal_in_progress: bool = False


_OWNER_KEY = f"{DOMAIN}_owner"


def _owner(hass: HomeAssistant) -> _LifecycleOwner:
    """Return the hass-level lifecycle owner, creating it on first use."""
    owner = hass.data.get(_OWNER_KEY)
    if not isinstance(owner, _LifecycleOwner):
        owner = _LifecycleOwner()
        hass.data[_OWNER_KEY] = owner
    return owner


@asynccontextmanager
async def _owner_locked(hass: HomeAssistant, timeout: float):
    """Acquire the lifecycle lock, bounded: proceed unlocked on timeout.

    Removal and unload must never hang behind a stuck write or a long
    hook run: on timeout they log and continue with best-effort ordering.
    """
    owner = _owner(hass)
    try:
        await asyncio.wait_for(owner.lock.acquire(), timeout)
    except TimeoutError:
        LOG.warning(
            "Restart Hooks: lifecycle lock busy; continuing without it"
        )
        yield owner, False
        return
    try:
        yield owner, True
    finally:
        owner.lock.release()

_boot_warning_logged = False


@dataclass
class RestartHooksData:
    """Runtime data for a Restart Hooks config entry."""

    store: RestartHooksStore
    marker: ShutdownMarker | None = None
    reason: str | None = None
    clean: bool | None = None
    previous_version: str | None = None
    pre_results: list[dict[str, Any]] = field(default_factory=list)
    post_results: list[dict[str, Any]] = field(default_factory=list)
    outstanding: dict[str, dict[str, Any]] = field(default_factory=dict)
    startup_listeners: list[Callable[[], None]] = field(default_factory=list)
    startup_task: asyncio.Task[None] | None = None
    setup_complete: bool = False
    # Fire-and-forget Store saves from the startup task (F4): cancelled and
    # drained on unload/removal so no delayed write recreates a deleted
    # marker.
    pending_saves: set[asyncio.Task[None]] = field(default_factory=set)


type RestartHooksConfigEntry = ConfigEntry[RestartHooksData]


def _session(hass: HomeAssistant) -> dict[str, Any]:
    """Return the per-HA-session record, shared across entry reloads."""
    record = hass.data.get(DOMAIN)
    if not isinstance(record, dict):
        record = {}
        hass.data[DOMAIN] = record
    return record


def _migrate_hook_refs(
    options: dict[str, Any], registry: er.EntityRegistry
) -> tuple[dict[str, Any], dict[str, str]]:
    """Map configured entity ids to entity registry ids (D15).

    The options flow stores registry ids, which survive renames; options
    written by older versions hold entity ids and are migrated here.
    Returns the (possibly unchanged) options and an old-ref -> id map.
    """
    ref_map: dict[str, str] = {}
    new_options = dict(options)
    for key in (CONF_PRE_SCRIPTS, CONF_POST_SCRIPTS):
        refs = list(options.get(key, []))
        new_refs: list[str] = []
        for ref in refs:
            entry = registry.async_get(ref) if "." in str(ref) else None
            if entry is not None and entry.id != ref:
                ref_map[str(ref)] = entry.id
                new_refs.append(entry.id)
            else:
                new_refs.append(ref)
        new_options[key] = new_refs
    return new_options, ref_map


def _migrate_outstanding_keys(
    outstanding: dict[str, dict[str, Any]], ref_map: dict[str, str]
) -> dict[str, dict[str, Any]]:
    """Rewrite outstanding-failure keys for migrated hook refs (D15)."""
    if not ref_map:
        return dict(outstanding)
    migrated: dict[str, dict[str, Any]] = {}
    for key, item in outstanding.items():
        hook, _, ref = key.partition(":")
        migrated[f"{hook}:{ref_map.get(ref, ref)}"] = item
    return migrated


async def async_setup_entry(hass: HomeAssistant, entry: RestartHooksConfigEntry) -> bool:
    """Set up Restart Hooks from a config entry."""
    owner = _owner(hass)
    record = hass.data.get(DOMAIN)
    fresh = not isinstance(record, dict) or _SESSION_DATA not in record
    if owner.removal_in_progress or (
        fresh and any(not task.done() for task in owner.inflight_writes)
    ):
        # A replacement entry while the previous removal — or one of its
        # writes — is still in flight: stay not-ready so HA retries after
        # it settled. The new entry must never see or mutate the old
        # owner's state (R2), and its first write must not race a stale
        # one (R3). Reloads of the same entry bypass this unless a removal
        # is running: they reuse the session record and owner.
        raise ConfigEntryNotReady(
            "Restart Hooks: a previous entry is still being removed"
        )
    session = _session(hass)
    if session.get(_SESSION_STARTUP_DONE):
        # Entry reload (or re-setup) within the same HA session: the startup
        # sequence already ran, so keep the last reason and run nothing new.
        data = session[_SESSION_DATA]
        entry.runtime_data = data
        LOG.info(
            "Restart Hooks reloaded; keeping reason=%s clean=%s",
            data.reason,
            data.clean,
        )
    elif _SESSION_DATA in session:
        # Set up again before the first startup finished (e.g. a reload
        # while still starting): keep the session record instead of
        # re-reading the Store, which holds this very session's marker.
        # The startup sequence is scheduled exactly once: now if HA is
        # already running (C8), otherwise on STARTED unless a task is
        # already pending.
        data = session[_SESSION_DATA]
        entry.runtime_data = data
        LOG.info(
            "Restart Hooks reloaded before startup; keeping reason=%s clean=%s",
            data.reason,
            data.clean,
        )
        remove_started_listener = async_schedule_startup(hass, entry)
        if remove_started_listener is not None:
            entry.async_on_unload(remove_started_listener)
    else:
        # Fresh setup, including re-adding after a removal: the entry is
        # back, so a new generation of saves may write. Stale in-flight
        # writes from the removed session carry the old generation and
        # still bail out.
        _owner(hass).removed = False
        store = RestartHooksStore(hass)
        marker = await store.async_load()
        data = RestartHooksData(store=store, marker=marker)
        entry.runtime_data = data
        session[_SESSION_DATA] = data
        # D15: options hold registry ids; migrate entity ids from older versions.
        registry = er.async_get(hass)
        new_options, ref_map = _migrate_hook_refs(dict(entry.options), registry)
        if ref_map:
            hass.config_entries.async_update_entry(entry, options=new_options)
        data.outstanding = _migrate_outstanding_keys(
            dict(marker.outstanding) if marker is not None else {}, ref_map
        )
        boot_timestamp = _async_boot_timestamp(hass)
        data.reason, data.clean = determine_reason(
            marker, HA_VERSION, boot_timestamp
        )
        data.previous_version = marker.version if marker is not None else None
        if marker is not None:
            # The results of the shutdown that just happened belong to this startup.
            # An empty post list must not overwrite stored results (N6).
            data.pre_results = [dict(result) for result in marker.pre_results]
            data.post_results = [dict(result) for result in marker.post_results]
        LOG.info(
            "Restart Hooks: previous shutdown clean=%s, reason=%s",
            data.clean,
            data.reason,
        )
        # Mark this session running at once, so an old marker can never make a
        # later crash look clean. Refreshed after STARTED (boot may appear).
        await _store_save(
            hass,
            store,
            _shutdown_marker(
                PHASE_RUNNING,
                dt_util.utcnow(),
                data.pre_results,
                data.post_results,
                data.outstanding,
                boot_timestamp,
            ),
        )
        remove_started_listener = async_schedule_startup(hass, entry)
        if remove_started_listener is not None:
            entry.async_on_unload(remove_started_listener)
    entry.async_on_unload(
        hass.async_add_shutdown_job(
            HassJob(_async_shutdown_job, "restart_hooks_shutdown"), hass, entry
        )
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    data.setup_complete = True
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> bool:
    """Unload a Restart Hooks config entry."""
    # getattr: setup may never have run, and HA drops runtime_data on unload.
    data = getattr(entry, "runtime_data", None)
    if data is not None:
        # Ordered with dispatch checks and saves; a reload during shutdown
        # (P4) must not disturb the hass-level shutdown records, which live
        # in the owner (not per-entry unload hooks) and survive this.
        async with _owner_locked(hass, STARTUP_CANCEL_WAIT):
            # Stop a running startup (post-hook) task before the platforms go.
            await async_cancel_startup(data)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: RestartHooksConfigEntry,  # noqa: ARG001
) -> None:
    """Remove the entry: drop the stored marker and this integration's issues.

    Without this, re-adding the integration after an HA restart would read
    the leftover ``running`` marker and report a false crash. Serialized
    with dispatch and saves through the lifecycle lock (S1): in-flight
    inner writes finish (or self-clean) before the unlink, so removing
    during a run can never start — or persist — another hook (P1, P4, P5).
    """
    owner = _owner(hass)
    # Flag and invalidate first: pending saves bail out instead of writing,
    # and stale in-flight writes carry the old generation. The in-progress
    # flag keeps fresh setups not-ready until the removal settled (R2).
    owner.removed = True
    owner.generation += 1
    owner.removal_in_progress = True
    try:
        # getattr: HA drops runtime_data when the entry unloads before removal.
        data = getattr(entry, "runtime_data", None)
        if data is not None:
            # Removal runs after unload, but cancel explicitly so no orphaned
            # startup task can recreate the store file after it is deleted.
            await async_cancel_startup(data)
        # Drain in-flight inner writes (including the executor part),
        # bounded: a write dispatched before removal but completing after it
        # unlinks what it just wrote, so the unlink below wins (P5).
        pending = [
            task for task in list(owner.inflight_writes) if not task.done()
        ]
        if pending:
            await asyncio.wait(set(pending), timeout=SAVE_DRAIN_TIMEOUT)
            if any(not task.done() for task in pending):
                LOG.warning(
                    "Restart Hooks: a Store write did not finish; "
                    "it will clean up after itself"
                )
        # Unlink under the lock so no save can interleave; proceed without
        # it (bounded) rather than hang removal behind a stuck write.
        async with _owner_locked(hass, JOB_HOOK_BUDGET + JOB_CLEANUP_WAIT):
            store = RestartHooksStore(hass)
            try:
                await store.async_remove()
            except Exception:  # noqa: BLE001 - removal is best effort
                LOG.exception(
                    "Restart Hooks: could not remove the stored marker"
                )
        # Drop the pending FINAL_WRITE listener: unlike unload (which keeps
        # it during a shutdown), removal ends the session's shutdown record.
        remover = owner.final_write_remove
        owner.final_write_remove = None
        owner.final_write_pending = False
        if remover is not None:
            try:
                remover()
            except Exception:  # noqa: BLE001 - removal is best effort
                LOG.exception(
                    "Restart Hooks: could not remove the write listener"
                )
        for domain, issue_id in list(ir.async_get(hass).issues):
            if domain == DOMAIN:
                ir.async_delete_issue(hass, domain, issue_id)
        hass.data.pop(DOMAIN, None)
    finally:
        owner.removal_in_progress = False


async def async_cancel_startup(data: RestartHooksData) -> None:
    """Cancel the background startup task and wait for it to settle (bounded).

    Called at shutdown before the pre hooks (C3/C4), on unload and on removal
    so no orphaned task can run post hooks or write the Store afterwards.
    Pending fire-and-forget Store saves are cancelled and drained too, so a
    delayed save cannot recreate a deleted marker (F4).
    """
    task = data.startup_task
    data.startup_task = None
    if task is not None and not task.done():
        task.cancel()
        await asyncio.wait((task,), timeout=STARTUP_CANCEL_WAIT)
        if not task.done():
            LOG.warning("Restart Hooks startup task did not stop; continuing anyway")
    saves = [save for save in list(data.pending_saves) if not save.done()]
    for save in saves:
        save.cancel()
    if saves:
        await asyncio.wait(saves, timeout=STARTUP_CANCEL_WAIT)


def _timeout_option(
    options: dict[str, Any],
    key: str,
    default: float,
    maximum: float | None = None,
) -> float:
    """Return a timeout option as a positive float, clamped to the maximum."""
    try:
        value = float(options.get(key, default))
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    if maximum is not None:
        return min(value, maximum)
    return value


def _warn_boot_once(message: str, *args: Any) -> None:
    """Log an unexpected boot-time failure as a warning once, then debug."""
    global _boot_warning_logged  # noqa: PLW0603 - process-wide once flag
    if _boot_warning_logged:
        LOG.debug(message, *args)
    else:
        _boot_warning_logged = True
        LOG.warning(message, *args)


def _async_boot_timestamp(hass: HomeAssistant) -> str | None:
    """Return the Supervisor host boot timestamp, or None when unknown."""
    try:
        from homeassistant.components.hassio import exceptions as hassio_exceptions
        from homeassistant.components.hassio.coordinator import get_host_info
    except ImportError:
        # Very old Home Assistant without the hassio helpers.
        _warn_boot_once("Restart Hooks: hassio helpers unavailable; boot time unknown")
        return None
    try:
        info = get_host_info(hass)
    except hassio_exceptions.HassioNotReadyError:
        # Supervisor data not cached yet (normal early in startup); the
        # STARTED handler retries once.
        LOG.debug("Restart Hooks: Supervisor host info not ready yet")
        return None
    except Exception as err:  # noqa: BLE001 - any other failure is also unknown
        _warn_boot_once("Restart Hooks: could not read host boot time: %s", err)
        return None
    if not isinstance(info, dict):
        LOG.debug("Restart Hooks: Supervisor host info unavailable")
        return None
    value = info.get("boot_timestamp")
    return str(value) if value is not None else None


async def _write_marker(
    hass: HomeAssistant, store: RestartHooksStore, marker: ShutdownMarker
) -> None:
    """Write one marker; self-clean when the entry was removed mid-write.

    The write runs as an inner task that is never cancelled, only waited
    for (bounded) on removal. A write dispatched before removal but
    completing after it unlinks what it just wrote, so nothing persists
    after removal (P5). A write from a stale generation (a removal happened
    between dispatch and completion) bails out instead.
    """
    owner = _owner(hass)
    generation = owner.generation
    # Ordered with removal under the lock, but never held across the write:
    # the removal drain plus the post-write checks below close the race,
    # and a stuck executor write must not stall unload or removal.
    async with owner.lock:
        if _owner(hass) is not owner or owner.generation != generation:
            return
        if owner.removed:
            return
    try:
        # Serialized against the fix flow's load → modify → save under
        # write_lock (never nested with the lifecycle lock).
        async with owner.write_lock:
            await store.async_save(marker)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - one bad write never fails shutdown
        LOG.exception("Restart Hooks: could not save the marker")
        return
    if owner.removed:
        # Removal landed while the write (including the executor part) was
        # in flight: drop what we just wrote (P5). Checked before the
        # generation: a removed session's write must never survive, while a
        # stale generation after a re-add is left alone (the re-add reset
        # the flag and owns the file now).
        with suppress(Exception):
            await store.async_remove()
        return
    if _owner(hass) is not owner or owner.generation != generation:
        return


async def _store_save(
    hass: HomeAssistant, store: RestartHooksStore, marker: ShutdownMarker
) -> None:
    """Save one marker via a tracked inner write that removal waits for.

    Every Store save goes through here so removal can drain in-flight
    writes (including the executor part) before unlinking (P5). Never
    raises except CancelledError; logs failures instead.
    """
    owner = _owner(hass)
    generation = owner.generation
    if _owner(hass) is not owner or owner.generation != generation:
        return
    if owner.removed:
        return
    write_task = hass.async_create_task(_write_marker(hass, store, marker))
    owner.inflight_writes.add(write_task)

    def _forget(task: asyncio.Task[None]) -> None:
        owner.inflight_writes.discard(task)
        if task.done() and not task.cancelled():
            with suppress(Exception):
                task.exception()

    write_task.add_done_callback(_forget)
    # Shielded: cancelling the outer save (unload/removal drain) must not
    # kill the inner write — removal waits for it instead, and it
    # self-cleans when the entry is gone (P5).
    await asyncio.shield(write_task)


def _dispatch_gate(
    hass: HomeAssistant, entry_id: str, script_keys: set[str] | None = None
) -> Callable[[str], Any]:
    """Return the per-hook dispatch gate for one entry's run (S1/S2).

    ``script_keys`` is passed only by the startup post-hook pass (one config
    read for the pass). The shutdown pre-hook job never passes it: a missing
    service is skip-and-keep there, with no pruning and no config read.
    """

    async def _gate(ref: str) -> str:
        return await check_hook_dispatch(hass, entry_id, ref, script_keys)

    return _gate


def _dispatch_on_skip(
    hass: HomeAssistant, data: RestartHooksData, hook: str
) -> Callable[[str, str], None]:
    """Return the skip handler: drop the failure and issue, log the reason."""

    def _on_skip(ref: str, reason: str) -> None:
        # Rebind (never mutate): the fix-flow restore tells a newer
        # outcome apart from the map it popped from by object identity.
        data.outstanding = drop_hook_failure(
            hass, data.outstanding, hook, ref, reason
        )

    return _on_skip


def _shutdown_marker(
    phase: str,
    at: datetime,
    pre_results: list[dict[str, Any]],
    post_results: list[dict[str, Any]],
    outstanding: dict[str, dict[str, Any]],
    boot_timestamp: str | None,
) -> ShutdownMarker:
    """Build the marker saved across the restart."""
    return ShutdownMarker(
        phase=phase,
        at=at.isoformat(),
        version=HA_VERSION,
        boot_timestamp=boot_timestamp,
        pre_results=[dict(result) for result in pre_results],
        post_results=[dict(result) for result in post_results],
        outstanding={key: dict(item) for key, item in outstanding.items()},
    )


async def _pre_sequence(
    hass: HomeAssistant,
    entry_id: str,
    data: RestartHooksData,
    refs: list[str],
    per_hook_timeout: float,
    total_timeout: float,
    state: dict[str, bool],
    cleanup_deadline: float | None = None,
) -> None:
    """Run the pre hooks; the caller enforces the hard shutdown budget (D13).

    Results are appended to ``data.pre_results`` and reconciled into
    ``data.outstanding`` as each hook ends, so a cancelled run keeps partial
    results. An in-flight hook cut by the caller's bound never confirmed
    success, so it is recorded as no_confirmation (D12), not ok — unless it
    had already timed out, in which case the timeout result stands (F1).
    Each hook is gated immediately before it runs: deleted, disabled or
    removed-entry hooks are skipped, never run (P1/P2/P3). Skipped hooks
    drop their outstanding failure and issue instead of recording. Never
    raises except CancelledError.
    """
    # (hook ref, recorded script name, entity id) for the hook currently
    # running. The recorded name resolves registry ids to entity ids, like
    # run_one_hook.
    current: tuple[str, str, str | None] | None = None
    # F1: one cleanup owner per attempt. A hook that timed out records
    # STATUS_TIMEOUT here before its turn-off; the cancellation handler
    # below then preserves the timeout and skips its own turn-off instead
    # of killing whatever runs next.
    cleanup_state: dict[str, str] = {}

    def _started(ref: str) -> None:
        nonlocal current
        try:
            _, _, entity_id = _resolve_hook(hass, ref)
        except (ValueError, AttributeError):
            entity_id = None
        current = (ref, entity_id or ref, entity_id)

    def _progress(result: dict[str, Any]) -> None:
        nonlocal current
        data.pre_results.append(result)
        ref = current[0] if current is not None else str(result.get("script", ""))
        data.outstanding = reconcile_outstanding(
            data.outstanding, "pre", [ref], [result]
        )
        current = None

    try:
        await async_run_hooks(
            hass,
            refs,
            per_hook_timeout=per_hook_timeout,
            total_timeout=total_timeout,
            started=_started,
            progress=_progress,
            cleanup_state=cleanup_state,
            gate=_dispatch_gate(hass, entry_id),
            on_skip=_dispatch_on_skip(hass, data, "pre"),
        )
    except asyncio.CancelledError:
        if current is not None:
            ref, script, entity_id = current
            if cleanup_state.get(ref) == STATUS_TIMEOUT:
                # The hook had already timed out and its turn-off was cut
                # by the budget: keep the timeout, never turn off twice.
                cut: dict[str, Any] = {
                    "script": script,
                    "status": STATUS_TIMEOUT,
                    "error": "timeout",
                }
            else:
                cut = {
                    "script": script,
                    "status": STATUS_NO_CONFIRMATION,
                    "error": (
                        "shutdown budget spent"
                        if state.get("budget_spent")
                        else "interrupted before confirmation"
                    ),
                }
            data.pre_results.append(cut)
            data.outstanding = reconcile_outstanding(
                data.outstanding, "pre", [ref], [cut]
            )
            current = None
            if cut["status"] != STATUS_TIMEOUT:
                # D17: stop the cut hook's script so it cannot act later.
                # Bounded by the caller's remaining cap (F1); never fails
                # the job.
                if cleanup_deadline is None:
                    bound = HOOK_TURN_OFF_WAIT
                else:
                    bound = max(0.1, cleanup_deadline - time.monotonic())
                with suppress(asyncio.CancelledError):
                    await _async_turn_off_hook(hass, entity_id, bound)
        raise
    except Exception:  # noqa: BLE001 - one bad sequence never fails shutdown
        LOG.exception("Restart Hooks: pre-hook sequence failed")


async def _async_shutdown_job(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> None:
    """Stage 1 shutdown job: run the pre-restart hooks, then save clean.

    Registered with ``hass.async_add_shutdown_job`` (Stage 1 of shutdown, 20 s
    shared), never as an ``EVENT_HOMEASSISTANT_STOP`` listener: scripts are
    stopped there and later script runs silently do nothing.

    The clean marker saved at FINAL_WRITE is the only shutdown write (D13).
    The pre-hook run is bounded by a hard deadline measured from job start so
    the job always returns by ~15 s, cancellation cleanup included. A second
    overlapping shutdown job awaits the first job's bounded run instead of
    starting another one (B2).
    """
    data = entry.runtime_data
    # The job captures the hass-level owner (S1): a reload during the
    # shutdown reuses the same pending run and FINAL_WRITE listener (P4).
    owner = _owner(hass)
    job_start = time.monotonic()
    existing = owner.shutdown_future
    if existing is not None and not existing.done():
        # Another shutdown job is already running the pre hooks: await its
        # bounded run instead of starting a second one.
        with suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(
                asyncio.shield(existing),
                timeout=max(0.0, JOB_HOOK_BUDGET - (time.monotonic() - job_start)),
            )
        return
    if existing is not None:
        if existing.cancelled():
            # A stale future from a cancelled stop: start fresh (N1).
            owner.shutdown_future = None
        else:
            # The first job already ran the hooks to completion (W2).
            return
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    # Set before any await: this is also the integration's own "a shutdown
    # is in progress" flag for the startup side (B1).
    owner.shutdown_future = future

    async def _save_clean() -> None:
        await _store_save(
            hass,
            data.store,
            _shutdown_marker(
                PHASE_CLEAN,
                dt_util.utcnow(),
                data.pre_results,
                data.post_results,
                data.outstanding,
                _async_boot_timestamp(hass),
            ),
        )

    @callback
    def _save_clean_marker(_event: Event) -> None:
        # The listener fires once; drop the pending record with it. Removal
        # drops the listener explicitly instead.
        owner.final_write_pending = False
        owner.final_write_remove = None

        def _swallow(task: asyncio.Task[None]) -> None:
            if task.done() and not task.cancelled():
                with suppress(Exception):
                    task.exception()

        save_task = hass.async_create_task(_save_clean())
        save_task.add_done_callback(_swallow)

    # Register the FINAL_WRITE listener first, before any await: it is the
    # only shutdown write. Tracked in the hass-level owner so a reload
    # during the shutdown reuses it (F3/P4) and a second job never
    # registers another one. No per-entry unload hook: unload must not
    # drop it while the shutdown is in progress.
    if not owner.final_write_pending:
        remove_final_write = _listen_once(
            hass, EVENT_HOMEASSISTANT_FINAL_WRITE, _save_clean_marker
        )
        owner.final_write_pending = True
        owner.final_write_remove = remove_final_write

    seq: asyncio.Task[None] | None = None
    try:
        # A startup (post-hook) task still running is cancelled before the
        # pre hooks, so post hooks never continue into the shutdown.
        await async_cancel_startup(data)

        if not data.setup_complete:
            # The entry was still setting up when the shutdown started; its
            # scripts may not exist yet, so the pre hooks are skipped.
            LOG.warning(
                "Restart Hooks: shutdown started before setup finished; "
                "pre hooks skipped"
            )
            return

        options = dict(entry.options)
        pre_scripts: list[str] = [
            str(ref) for ref in options.get(CONF_PRE_SCRIPTS, [])
        ]
        per_hook_timeout = _timeout_option(
            options,
            CONF_PRE_HOOK_TIMEOUT,
            DEFAULT_PRE_HOOK_TIMEOUT,
            MAX_PRE_HOOK_TIMEOUT,
        )
        total_timeout = _timeout_option(
            options,
            CONF_PRE_TOTAL_TIMEOUT,
            DEFAULT_PRE_TOTAL_TIMEOUT,
            MAX_PRE_TOTAL_TIMEOUT,
        )

        # Start fresh: if this job is cancelled, FINAL_WRITE saves whatever
        # hooks finished, not the previous run's results.
        data.pre_results = []

        # Set when the sequence is cut by the budget (not by job
        # cancellation), so the in-flight hook is recorded with the right
        # reason.
        state: dict[str, bool] = {}
        # Absolute cap for the whole job: hooks run until the hook budget,
        # then cleanup (cancel wait, one bounded turn-off) shares the rest.
        # The job always returns by job start + hook budget + cleanup wait.
        job_cap = job_start + JOB_HOOK_BUDGET + JOB_CLEANUP_WAIT
        seq = asyncio.ensure_future(
            _pre_sequence(
                hass,
                entry.entry_id,
                data,
                pre_scripts,
                per_hook_timeout,
                total_timeout,
                state,
                # The cut hook's turn-off is bounded by this deadline (F1).
                cleanup_deadline=job_cap,
            )
        )

        def _silence(task: asyncio.Task[None]) -> None:
            if task.done() and not task.cancelled():
                task.exception()

        seq.add_done_callback(_silence)
        try:
            budget_left = max(0.0, JOB_HOOK_BUDGET - (time.monotonic() - job_start))
            await asyncio.wait_for(asyncio.shield(seq), timeout=budget_left)
        except TimeoutError:
            state["budget_spent"] = True
            LOG.warning(
                "Restart Hooks: pre hooks exceeded the shutdown budget; cancelling"
            )
            seq.cancel()
            await asyncio.wait(
                (seq,), timeout=max(0.0, job_cap - time.monotonic())
            )
            if not seq.done():
                LOG.error(
                    "Restart Hooks: pre-hook sequence did not stop; "
                    "continuing shutdown without it"
                )
    except asyncio.CancelledError:
        # The job itself is being cancelled: stop the sequence, clear the
        # session guard so a cancelled stop cannot disarm later shutdowns,
        # and propagate. FINAL_WRITE still fires for a real shutdown and
        # saves whatever was recorded.
        if seq is not None:
            seq.cancel()
            await asyncio.wait((seq,), timeout=JOB_CLEANUP_WAIT)
        future.cancel()
        owner.shutdown_future = None
        raise
    finally:
        if not future.done():
            future.set_result(None)
