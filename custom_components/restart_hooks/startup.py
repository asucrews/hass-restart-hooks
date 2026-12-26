"""Startup handling: restart reason, event and post-startup hooks (D5-D7)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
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
    raise_hook_issues,
    raise_outstanding_issues,
    raise_unclean_issue,
    reconcile_outstanding,
)
from .runner import async_run_hooks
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
    if marker.version != current_version:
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
    as an entry background task so unload and removal cancel it. Never raises
    except CancelledError; failures are logged and the task is cleared.
    """
    from . import _SESSION_STARTUP_DONE, _session

    session = _session(hass)
    if session.get(_SESSION_STARTUP_DONE):
        return
    session[_SESSION_STARTUP_DONE] = True

    data = entry.runtime_data
    try:
        await _async_run_startup(hass, entry, data)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - the background task must end cleanly
        LOG.exception("Restart Hooks: startup sequence failed")
    finally:
        data.startup_task = None


async def _async_run_startup(
    hass: HomeAssistant,
    entry: RestartHooksConfigEntry,
    data: RestartHooksData,
) -> None:
    """Run the startup sequence. Stops early once a shutdown starts (C3)."""
    from . import _shutdown_marker, _timeout_option

    options = dict(entry.options)

    # The Supervisor may not have reported the host info yet at setup time;
    # retry now that startup has completed (post hooks wait for this).
    boot_timestamp = await _async_boot_timestamp_ready(hass)
    if hass.is_stopping:
        return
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
        await data.store.async_save(
            _shutdown_marker(
                PHASE_RUNNING,
                dt_util.utcnow(),
                data.pre_results,
                data.post_results,
                data.outstanding,
                boot_timestamp,
            )
        )

    # D14: re-raise every outstanding failure. The issue registry is not
    # persistent, so the Store map is the source of truth; pre-hook failures
    # from the shutdown that just happened are already in data.outstanding
    # (reconciled by the shutdown job).
    raise_outstanding_issues(hass, data.outstanding)
    if reason == REASON_UNCLEAN and data.marker is not None:
        # No marker means first install, not a crash: no issue.
        marker_at = data.marker.at
        raise_unclean_issue(hass, marker_at)

    def _refresh_entities() -> None:
        for listener in list(data.startup_listeners):
            listener()

    _refresh_entities()

    if hass.is_stopping:
        return
    event_data = hook_variables(data)
    hass.bus.async_fire(EVENT_RESTART_HOOKS_STARTED, event_data)
    LOG.info(
        "Restart Hooks: previous shutdown clean=%s, reason=%s", clean, reason
    )

    post_scripts: list[str] = [str(ref) for ref in options.get(CONF_POST_SCRIPTS, [])]
    post_timeout = _timeout_option(
        options, CONF_POST_HOOK_TIMEOUT, DEFAULT_POST_HOOK_TIMEOUT
    )
    current_ref: str | None = None

    def _started(ref: str) -> None:
        nonlocal current_ref
        current_ref = ref

    def _progress(result: dict[str, Any]) -> None:
        nonlocal current_ref
        data.post_results.append(result)
        data.outstanding = reconcile_outstanding(
            data.outstanding,
            "post",
            [current_ref or str(result.get("script", ""))],
            [result],
        )
        current_ref = None
        # Post-hook failures raise at once, while HA is running (D14).
        raise_hook_issues(
            hass, "post", [result], dt_util.utcnow().isoformat()
        )

    data.post_results = []
    await async_run_hooks(
        hass,
        post_scripts,
        per_hook_timeout=post_timeout,
        variables=event_data,
        started=_started,
        progress=_progress,
        abort=lambda: hass.is_stopping,
    )
    _refresh_entities()
    if hass.is_stopping:
        return
    # Persist the results so the status survives another restart. An empty
    # post list must not overwrite stored results with [] (N6).
    marker = await data.store.async_load()
    pre_results = data.pre_results or (marker.pre_results if marker else [])
    post_results = data.post_results or (marker.post_results if marker else [])
    await data.store.async_save(
        ShutdownMarker(
            phase=PHASE_RUNNING,
            at=dt_util.utcnow().isoformat(),
            version=HA_VERSION,
            boot_timestamp=boot_timestamp,
            pre_results=[dict(result) for result in pre_results],
            post_results=[dict(result) for result in post_results],
            outstanding=dict(data.outstanding),
        )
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
    else None.
    """
    from . import _SESSION_STARTUP_DONE, _session

    data = entry.runtime_data
    session = _session(hass)
    if session.get(_SESSION_STARTUP_DONE):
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
        data.startup_task = entry.async_create_background_task(
            hass, _startup_wrapper(hass, entry), "restart_hooks_startup"
        )

    return _listen_once(hass, EVENT_HOMEASSISTANT_STARTED, _on_started)
