"""Startup handling: restart reason, event and post-startup hooks (D5-D7)."""

from __future__ import annotations

import logging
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
from .issues import raise_hook_issues, raise_unclean_issue
from .runner import async_run_hooks
from .store import ShutdownMarker

if TYPE_CHECKING:
    from . import RestartHooksConfigEntry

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
    ``first_start`` with an unknown clean state. A ``shutting_down`` marker
    means the previous shutdown never reached FINAL_WRITE: crash, kill or
    power loss. A ``running`` marker means the previous session crashed, or
    was killed, mid-run. A version change means a core update. A changed host
    boot timestamp means a host reboot. When the boot time is unknown, a
    clean shutdown that was not an update is reported as
    ``restart_or_reboot``.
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


async def async_handle_startup(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> None:
    """Finish startup: finalize the reason, fire the event, run post hooks.

    Runs once per HA session; entry reloads reuse the recorded outcome.
    """
    from . import (
        _SESSION_STARTUP_DONE,
        _async_boot_timestamp,
        _session,
        _shutdown_marker,
        _timeout_option,
    )

    session = _session(hass)
    if session.get(_SESSION_STARTUP_DONE):
        return
    session[_SESSION_STARTUP_DONE] = True

    data = entry.runtime_data
    options = dict(entry.options)

    # The Supervisor may not have reported the host info yet at setup time;
    # retry once now that startup has completed (D5).
    boot_timestamp = _async_boot_timestamp(hass)
    reason, clean = determine_reason(data.marker, HA_VERSION, boot_timestamp)
    if (reason, clean) != (data.reason, data.clean):
        LOG.info(
            "Restart Hooks finalized restart reason as %s (was %s)",
            reason,
            data.reason,
        )
        data.reason = reason
        data.clean = clean
    await data.store.async_save(
        _shutdown_marker(
            PHASE_RUNNING, dt_util.utcnow(), data.pre_results, boot_timestamp
        )
    )

    # Pre-hook failures surface as Repairs issues at the next startup (D8):
    # an issue created during shutdown itself could be lost.
    marker_at = data.marker.at if data.marker is not None else None
    raise_hook_issues(hass, "pre", data.pre_results, marker_at or "unknown")
    if reason == REASON_UNCLEAN and data.marker is not None:
        # No marker means first install, not a crash: no issue.
        raise_unclean_issue(hass, marker_at)

    def _refresh_entities() -> None:
        for listener in list(data.startup_listeners):
            listener()

    _refresh_entities()

    event_data = hook_variables(data)
    hass.bus.async_fire(EVENT_RESTART_HOOKS_STARTED, event_data)
    LOG.info(
        "Restart Hooks: previous shutdown clean=%s, reason=%s", clean, reason
    )

    post_scripts: list[str] = list(options.get(CONF_POST_SCRIPTS, []))
    post_timeout = _timeout_option(
        options, CONF_POST_HOOK_TIMEOUT, DEFAULT_POST_HOOK_TIMEOUT
    )
    data.post_results = await async_run_hooks(
        hass,
        post_scripts,
        per_hook_timeout=post_timeout,
        variables=event_data,
    )
    # Post-hook failures raise a Repairs issue at once (D8): HA is running,
    # so the issue is saved. Fixed hooks clear their issue.
    raise_hook_issues(
        hass, "post", data.post_results, dt_util.utcnow().isoformat()
    )
    _refresh_entities()
    # Persist the post results so the status survives another restart.
    marker = await data.store.async_load()
    pre_results = data.pre_results
    if marker is not None:
        pre_results = marker.pre_results or data.pre_results
    await data.store.async_save(
        ShutdownMarker(
            phase=PHASE_RUNNING,
            at=dt_util.utcnow().isoformat(),
            version=HA_VERSION,
            boot_timestamp=boot_timestamp,
            pre_results=pre_results,
            post_results=[dict(result) for result in data.post_results],
        )
    )


@callback
def async_schedule_startup(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> Callable[[], None] | None:
    """Run the startup sequence after STARTED, or at once if already started.

    Returns the STARTED listener remover when one was registered, else None.
    """
    if hass.state is CoreState.running:
        hass.async_create_task(async_handle_startup(hass, entry))
        return None

    @callback
    def _on_started(_event: Event) -> None:
        hass.async_create_task(async_handle_startup(hass, entry))

    return _listen_once(hass, EVENT_HOMEASSISTANT_STARTED, _on_started)
