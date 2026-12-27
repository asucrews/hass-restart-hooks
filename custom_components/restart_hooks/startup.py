"""Startup handling: restart reason, event and post-startup hooks (D5-D7)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import (
    EVENT_HOMEASSISTANT_STARTED,
    CoreState,
    Event,
    HomeAssistant,
    callback,
)
from homeassistant.util import dt as dt_util

from .const import (
    BOOT_RETRY_INTERVAL,
    BOOT_RETRY_TIMEOUT,
    CONF_POST_HOOK_TIMEOUT,
    CONF_POST_SCRIPTS,
    CONF_PRE_SCRIPTS,
    DEFAULT_POST_HOOK_TIMEOUT,
    EVENT_RESTART_HOOKS_STARTED,
    PHASE_CLEAN,
    PHASE_RUNNING,
    PHASE_SHUTTING_DOWN,
    REASON_CORE_UPDATE,
    REASON_FIRST_START,
    REASON_HOST_REBOOT,
    REASON_RESTART,
    REASON_RESTART_OR_REBOOT,
    REASON_UNCLEAN,
)
from .issues import (
    prune_outstanding,
    raise_hook_issues,
    raise_outstanding_issues,
    raise_unclean_issue,
    reconcile_outstanding,
    sweep_stale_hook_issues,
)
from .runner import (
    STATUS_NO_CONFIRMATION,
    STATUS_TIMEOUT,
    async_run_hooks,
)
from .store import ShutdownMarker

if TYPE_CHECKING:
    from . import RestartHooksConfigEntry, RestartHooksData

LOG = logging.getLogger(__name__)


def _listen_once(
    hass: HomeAssistant, event_type: str, listener: Callable[[Event], None]
) -> Callable[[], None]:
    """Listen for one event; return a remover that is safe after firing.

    Calling the remover that ``async_listen_once`` returns after the event
    already fired logs "Unable to remove unknown job listener", so unload
    and reload after startup (or a shutdown that reached FINAL_WRITE) would
    spam the log. The flag makes the remover a no-op once fired.
    """
    fired = False

    @callback
    def _handler(event: Event) -> None:
        nonlocal fired
        fired = True
        listener(event)

    remove = hass.bus.async_listen_once(event_type, _handler)

    @callback
    def _remove() -> None:
        if not fired:
            remove()

    return _remove


def determine_reason(
    marker: ShutdownMarker | None,
    current_version: str,
    current_boot: str | None,
) -> tuple[str, bool | None]:
    """Work out why Home Assistant last restarted (D5).

    Returns (reason, clean). No marker means the integration was just added:
    ``first_start`` with an unknown clean state. A ``clean`` marker that is
    missing the running session's refresh (crash between setup and STARTED)
    cannot happen: setup rewrites the marker at once. A ``shutting_down``
    marker means the previous shutdown never reached FINAL_WRITE: crash, kill
    or power loss. A ``running`` marker means the running session crashed, or
    was killed, before FINAL_WRITE. A version change means a core update (or a
    downgrade/rollback, which also changes the version). A changed host boot
    timestamp means a host reboot. When the boot time is unknown (for example
    on installs without a Supervisor), a clean shutdown that was not an
    update is reported as ``restart_or_reboot``.
    """
    if marker is None:
        return REASON_FIRST_START, None
    if marker.phase in (PHASE_SHUTTING_DOWN, PHASE_RUNNING):
        return REASON_UNCLEAN, False
    if marker.phase != PHASE_CLEAN:
        LOG.warning(
            "Restart Hooks found an unexpected marker phase %r; treating as unclean",
            marker.phase,
        )
        return REASON_UNCLEAN, False
    if marker.version is not None and marker.version != current_version:
        # A missing version (v1 markers) cannot prove an update happened.
        return REASON_CORE_UPDATE, True
    if marker.boot_timestamp is None or current_boot is None:
        return REASON_RESTART_OR_REBOOT, True
    if marker.boot_timestamp != current_boot:
        return REASON_HOST_REBOOT, True
    return REASON_RESTART, True


def hook_variables(data: Any) -> dict[str, Any]:
    """Return the variables passed to every post-startup hook (D6)."""
    return {
        "reason": data.reason,
        "clean": data.clean,
        "previous_version": data.previous_version,
    }


async def _async_boot_timestamp_ready(hass: HomeAssistant) -> str | None:
    """Return the Supervisor host boot timestamp, retrying after STARTED (N4).

    The Supervisor may not have cached the host info yet when setup runs, so
    the startup task retries for a bounded time. Installs without a
    Supervisor never have a boot time, so they do not wait at all and always
    report ``restart_or_reboot``. Returns None early if a shutdown starts.
    """
    from . import _async_boot_timestamp

    timestamp = _async_boot_timestamp(hass)
    if timestamp is not None:
        return timestamp
    if "hassio" not in hass.config.components:
        return None
    deadline = time.monotonic() + BOOT_RETRY_TIMEOUT
    while time.monotonic() < deadline:
        if hass.is_stopping:
            return None
        await asyncio.sleep(BOOT_RETRY_INTERVAL)
        if hass.is_stopping:
            return None
        timestamp = _async_boot_timestamp(hass)
        if timestamp is not None:
            return timestamp
    LOG.debug(
        "Restart Hooks: Supervisor host info still missing after %s s; "
        "treating boot time as unknown",
        BOOT_RETRY_TIMEOUT,
    )
    return None


async def async_handle_startup(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> None:
    """Finish startup: finalize the reason, fire the event, run post hooks.

    Runs once per HA session; entry reloads reuse the recorded outcome. Runs
    as an entry background task so unload and removal cancel it (B4: a reload
    that interrupts the sequence reschedules the unfinished work exactly
    once instead of losing it). Never raises except CancelledError; failures
    are logged and the task ref is cleared only if it is still ours.
    """
    from . import _SESSION_STARTUP_DONE, _session

    session = _session(hass)
    if session.get(_SESSION_STARTUP_DONE):
        return

    data = entry.runtime_data
    self_task = asyncio.current_task()
    try:
        if await _async_run_startup(hass, entry, data):
            session[_SESSION_STARTUP_DONE] = True
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the background task must end cleanly
        LOG.exception("Restart Hooks: startup sequence failed")
    finally:
        if data.startup_task is self_task:
            data.startup_task = None


def _shutdown_started(hass: HomeAssistant) -> bool:
    """Return True once this session's Stage 1 shutdown job has begun (B1)."""
    from . import _owner

    return _owner(hass).shutdown_future is not None


async def _async_run_startup(
    hass: HomeAssistant,
    entry: RestartHooksConfigEntry,
    data: RestartHooksData,
) -> bool:
    """Run the startup sequence. Returns True only if it ran to the end.

    Stops early once a shutdown starts (C3/B1). Hooks that already completed
    this session (tracked in the session record) are not re-run, so a reload
    that interrupts the sequence reschedules only the unfinished work (B4).
    """
    from . import (
        _SESSION_EVENT_FIRED,
        _SESSION_POST_DONE,
        _dispatch_gate,
        _dispatch_on_skip,
        _owner,
        _session,
        _shutdown_marker,
        _store_save,
        _timeout_option,
    )
    from .runner import (
        _async_script_config_keys,
        _async_turn_off_hook,
        _resolve_hook,
    )

    session = _session(hass)
    options = dict(entry.options)
    pre_refs: list[str] = [str(ref) for ref in options.get(CONF_PRE_SCRIPTS, [])]
    post_refs: list[str] = [str(ref) for ref in options.get(CONF_POST_SCRIPTS, [])]

    # The Supervisor may not have reported the host info yet at setup time;
    # retry now that startup has completed (post hooks wait for this).
    boot_timestamp = await _async_boot_timestamp_ready(hass)
    if hass.is_stopping or _shutdown_started(hass):
        return False
    reason, clean = determine_reason(data.marker, HA_VERSION, boot_timestamp)
    if (reason, clean) != (data.reason, data.clean):
        LOG.info(
            "Restart Hooks finalized restart reason as %s (was %s)",
            reason,
            data.reason,
        )
        data.reason = reason
        data.clean = clean
    if not hass.is_stopping:
        await _store_save(
            hass,
            data.store,
            _shutdown_marker(
                PHASE_RUNNING,
                dt_util.utcnow(),
                data.pre_results,
                data.post_results,
                data.outstanding,
                boot_timestamp,
            ),
        )

    # D16: drop failures for hooks that are no longer configured or whose
    # script no longer exists, then re-raise whatever is still open. The
    # issue registry is not persistent, so the Store map is the source of
    # truth; pre-hook failures from the shutdown that just happened are
    # already in data.outstanding (reconciled by the shutdown job).
    # Deletion needs positive config proof: one raw config read for this
    # pass (a missing key with a clean load proves the script is gone; an
    # invalid-but-present key, an unreadable config, or any uncertainty
    # keeps the failure).
    script_keys = await _async_script_config_keys(hass)
    data.outstanding = prune_outstanding(
        hass, data.outstanding, pre_refs, post_refs, script_keys
    )
    raise_outstanding_issues(hass, data.outstanding)
    # B6: remove entity-id-based leftovers (renames now report under the
    # stable registry id).
    sweep_stale_hook_issues(hass, data.outstanding)
    if reason == REASON_UNCLEAN and data.marker is not None:
        # No marker means first install, not a crash: no issue.
        marker_at = data.marker.at
        raise_unclean_issue(hass, marker_at)

    def _refresh_entities() -> None:
        for listener in list(data.startup_listeners):
            listener()

    _refresh_entities()

    if hass.is_stopping or _shutdown_started(hass):
        return False
    if not session.get(_SESSION_EVENT_FIRED):
        event_data = hook_variables(data)
        hass.bus.async_fire(EVENT_RESTART_HOOKS_STARTED, event_data)
        session[_SESSION_EVENT_FIRED] = True
        LOG.info(
            "Restart Hooks: previous shutdown clean=%s, reason=%s", clean, reason
        )
    else:
        event_data = hook_variables(data)

    post_timeout = _timeout_option(
        options, CONF_POST_HOOK_TIMEOUT, DEFAULT_POST_HOOK_TIMEOUT
    )
    # B4: only hooks that have not completed this session run. An empty post
    # list keeps the loaded runtime results instead of clearing them (N6).
    # Gone or disabled hooks stay in the pending list: the dispatch gate
    # checks each hook immediately before it runs, so a mid-run deletion or
    # disable is still caught (P3); skips drop the failure instead of
    # recording.
    session.setdefault(_SESSION_POST_DONE, [])
    done_refs = set(session[_SESSION_POST_DONE])
    pending: list[str] = [ref for ref in post_refs if ref not in done_refs]
    if pending and not done_refs:
        # Fresh run: drop the previous session's results first.
        data.post_results = []
    current: tuple[str, str | None] | None = None
    # F1: one cleanup owner per attempt; shared with run_one_hook (see the
    # cancellation handler below).
    cleanup_state: dict[str, str] = {}
    # One raw config read for the post-dispatch pass: the per-hook gate
    # re-checks each hook immediately before it runs, but all checks in
    # this pass share these keys.
    post_keys = await _async_script_config_keys(hass)

    def _started(ref: str) -> None:
        nonlocal current
        try:
            _, _, entity_id = _resolve_hook(hass, ref)
        except (ValueError, AttributeError):
            entity_id = None
        current = (ref, entity_id)

    def _save_progress() -> None:
        if hass.is_stopping or _shutdown_started(hass):
            return
        if _owner(hass).removed:
            return
        save_task = hass.async_create_task(
            _save_running_marker(hass, data, boot_timestamp)
        )
        # Tracked so unload/removal cancels and drains pending saves: a
        # delayed save must never recreate a deleted marker (F4).
        data.pending_saves.add(save_task)
        save_task.add_done_callback(data.pending_saves.discard)

    def _progress(result: dict[str, Any]) -> None:
        nonlocal current
        data.post_results.append(result)
        ref = current[0] if current is not None else str(result.get("script", ""))
        data.outstanding = reconcile_outstanding(
            data.outstanding,
            "post",
            [ref],
            [result],
        )
        done = session.get(_SESSION_POST_DONE)
        if isinstance(done, list) and ref not in done:
            done.append(ref)
        current = None
        # Post-hook failures raise at once, while HA is running (D14).
        raise_hook_issues(
            hass, "post", [result], dt_util.utcnow().isoformat()
        )
        # B5: persist after each completed hook, so a crash mid-run keeps
        # earlier failures.
        _save_progress()

    try:
        await async_run_hooks(
            hass,
            pending,
            per_hook_timeout=post_timeout,
            variables=event_data,
            started=_started,
            progress=_progress,
            abort=lambda: hass.is_stopping or _shutdown_started(hass),
            cleanup_state=cleanup_state,
            gate=_dispatch_gate(hass, entry.entry_id, post_keys),
            on_skip=_dispatch_on_skip(hass, data, "post"),
        )
    except asyncio.CancelledError:
        if current is not None:
            # B5: the startup task was cancelled mid-hook (unload or
            # shutdown). The hook never confirmed, so it is recorded —
            # not silently dropped. A hook that had already timed out
            # keeps its timeout and gets no second turn-off (F1).
            ref, entity_id = current
            if cleanup_state.get(ref) == STATUS_TIMEOUT:
                cut: dict[str, Any] = {
                    "script": entity_id or ref,
                    "status": STATUS_TIMEOUT,
                    "error": "timeout",
                }
            else:
                cut = {
                    "script": entity_id or ref,
                    "status": STATUS_NO_CONFIRMATION,
                    "error": "interrupted before confirmation",
                }
            data.post_results.append(cut)
            data.outstanding = reconcile_outstanding(
                data.outstanding, "post", [ref], [cut]
            )
            done = session.get(_SESSION_POST_DONE)
            if isinstance(done, list) and ref not in done:
                done.append(ref)
            current = None
            raise_hook_issues(
                hass, "post", [cut], dt_util.utcnow().isoformat()
            )
            if cut["status"] != STATUS_TIMEOUT:
                # D17: stop the cut hook's script so it cannot act later.
                with suppress(asyncio.CancelledError):
                    await _async_turn_off_hook(hass, entity_id)
            _save_progress()
        raise
    _refresh_entities()
    if hass.is_stopping:
        return False
    # Persist the results so the status survives another restart. An empty
    # post list must not overwrite stored results with [] (N6).
    marker = await data.store.async_load()
    pre_results = data.pre_results or (marker.pre_results if marker else [])
    post_results = data.post_results or (marker.post_results if marker else [])
    await _store_save(
        hass,
        data.store,
        ShutdownMarker(
            phase=PHASE_RUNNING,
            at=dt_util.utcnow().isoformat(),
            version=HA_VERSION,
            boot_timestamp=boot_timestamp,
            pre_results=[dict(result) for result in pre_results],
            post_results=[dict(result) for result in post_results],
            outstanding=dict(data.outstanding),
        ),
    )
    return True


async def _save_running_marker(
    hass: HomeAssistant,
    data: RestartHooksData,
    boot_timestamp: str | None,
) -> None:
    """Persist the running marker with the latest results (B5).

    Called after each completed post hook so a crash mid-run keeps earlier
    failures. Routed through the tracked save protocol: removal drains or
    self-cleans in-flight writes, and a delayed save never recreates a
    deleted marker (F4). Best effort: failures are logged, never raised.
    """
    from . import _owner, _store_save

    if _owner(hass).removed:
        return
    try:
        marker = await data.store.async_load()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - best effort persistence
        LOG.exception("Restart Hooks: could not load the running marker")
        return
    if _owner(hass).removed:
        return
    pre_results = data.pre_results or (marker.pre_results if marker else [])
    post_results = data.post_results or (marker.post_results if marker else [])
    await _store_save(
        hass,
        data.store,
        ShutdownMarker(
            phase=PHASE_RUNNING,
            at=dt_util.utcnow().isoformat(),
            version=HA_VERSION,
            boot_timestamp=boot_timestamp,
            pre_results=[dict(result) for result in pre_results],
            post_results=[dict(result) for result in post_results],
            outstanding=dict(data.outstanding),
        ),
    )


async def _startup_wrapper(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> None:
    """Run the startup sequence, logging failures instead of raising."""
    try:
        await async_handle_startup(hass, entry)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - background tasks must end cleanly
        LOG.exception("Restart Hooks: startup task failed")


@callback
def async_schedule_startup(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> Callable[[], None] | None:
    """Schedule the startup sequence exactly once per HA session.

    Runs as an entry background task so unload and removal cancel it
    (C3/C4). Returns the STARTED listener remover when one was registered,
    else None. Never schedules once this session's shutdown has begun (B1):
    with the startup sequence unsafe, post hooks must not run.
    """
    from . import _SESSION_STARTUP_DONE, _session

    data = entry.runtime_data
    session = _session(hass)
    if session.get(_SESSION_STARTUP_DONE):
        return None
    if _shutdown_started(hass):
        return None
    if data.startup_task is not None and not data.startup_task.done():
        # Already scheduled or running (C8): never schedule twice.
        return None
    if hass.state is CoreState.running:
        data.startup_task = entry.async_create_background_task(
            hass, _startup_wrapper(hass, entry), "restart_hooks_startup"
        )
        return None

    @callback
    def _on_started(_event: Event) -> None:
        if _shutdown_started(hass):
            return
        data.startup_task = entry.async_create_background_task(
            hass, _startup_wrapper(hass, entry), "restart_hooks_startup"
        )

    return _listen_once(hass, EVENT_HOMEASSISTANT_STARTED, _on_started)
