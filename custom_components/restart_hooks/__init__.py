"""Restart Hooks integration: run scripts around restarts."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    CoreState,
    Event,
    HassJob,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DEFAULT_PRE_HOOK_TIMEOUT,
    DEFAULT_PRE_TOTAL_TIMEOUT,
    MAX_PRE_HOOK_TIMEOUT,
    MAX_PRE_TOTAL_TIMEOUT,
    PHASE_CLEAN,
    PHASE_RUNNING,
    PHASE_SHUTTING_DOWN,
    PLATFORMS,
)
from .const import DOMAIN as DOMAIN
from .runner import async_run_hooks
from .startup import _listen_once, async_schedule_startup, determine_reason
from .store import RestartHooksStore, ShutdownMarker

LOG = logging.getLogger(__name__)

# Set once per HA session when the startup sequence (reason, event, post
# hooks) has run. Entry reloads reuse the session record instead of running
# the sequence again.
_SESSION_STARTUP_DONE = "startup_done"
_SESSION_DATA = "data"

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
    startup_listeners: list[Callable[[], None]] = field(default_factory=list)


type RestartHooksConfigEntry = ConfigEntry[RestartHooksData]


def _session(hass: HomeAssistant) -> dict[str, Any]:
    """Return the per-HA-session record, shared across entry reloads."""
    record = hass.data.get(DOMAIN)
    if not isinstance(record, dict):
        record = {}
        hass.data[DOMAIN] = record
    return record


async def async_setup_entry(hass: HomeAssistant, entry: RestartHooksConfigEntry) -> bool:
    """Set up Restart Hooks from a config entry."""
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
        # Unloading the old entry removed its STARTED listener, unless a
        # startup task is already pending, so register again if needed.
        data = session[_SESSION_DATA]
        entry.runtime_data = data
        LOG.info(
            "Restart Hooks reloaded before startup; keeping reason=%s clean=%s",
            data.reason,
            data.clean,
        )
        if hass.state is not CoreState.running:
            remove_started_listener = async_schedule_startup(hass, entry)
            if remove_started_listener is not None:
                entry.async_on_unload(remove_started_listener)
    else:
        store = RestartHooksStore(hass)
        marker = await store.async_load()
        data = RestartHooksData(store=store, marker=marker)
        entry.runtime_data = data
        session[_SESSION_DATA] = data
        boot_timestamp = _async_boot_timestamp(hass)
        data.reason, data.clean = determine_reason(
            marker, HA_VERSION, boot_timestamp
        )
        data.previous_version = marker.version if marker is not None else None
        if marker is not None:
            # The results of the shutdown that just happened belong to this startup.
            data.pre_results = [dict(result) for result in marker.pre_results]
        LOG.info(
            "Restart Hooks: previous shutdown clean=%s, reason=%s",
            data.clean,
            data.reason,
        )
        # Mark this session running at once, so an old marker can never make a
        # later crash look clean (D5). Refreshed after STARTED (boot may appear).
        await store.async_save(
            _shutdown_marker(
                PHASE_RUNNING, dt_util.utcnow(), data.pre_results, boot_timestamp
            )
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
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> bool:
    """Unload a Restart Hooks config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: RestartHooksConfigEntry,  # noqa: ARG001
) -> None:
    """Remove the entry: drop the stored marker and this integration's issues.

    Without this, re-adding the integration after an HA restart would read
    the leftover ``running`` marker and report a false crash.
    """
    store = RestartHooksStore(hass)
    try:
        await store.async_remove()
    except Exception:  # noqa: BLE001 - removal is best effort
        LOG.exception("Restart Hooks: could not remove the stored marker")
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN:
            ir.async_delete_issue(hass, domain, issue_id)
    hass.data.pop(DOMAIN, None)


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


def _shutdown_marker(
    phase: str,
    at: datetime,
    pre_results: list[dict[str, Any]],
    boot_timestamp: str | None,
) -> ShutdownMarker:
    """Build the marker saved across the restart."""
    return ShutdownMarker(
        phase=phase,
        at=at.isoformat(),
        version=HA_VERSION,
        boot_timestamp=boot_timestamp,
        pre_results=[dict(result) for result in pre_results],
    )


async def _async_shutdown_job(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> None:
    """Stage 1 shutdown job: save the marker and run the pre-restart hooks.

    Registered with ``hass.async_add_shutdown_job`` (Stage 1 of shutdown, 20 s
    shared), never as an ``EVENT_HOMEASSISTANT_STOP`` listener: scripts are
    stopped there and later script runs silently do nothing.
    """
    data = entry.runtime_data
    options = dict(entry.options)
    pre_scripts: list[str] = list(options.get(CONF_PRE_SCRIPTS, []))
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
    boot_timestamp = _async_boot_timestamp(hass)

    # Start fresh: if this job is cancelled (Stage 1 timeout), the FINAL_WRITE
    # listener below saves whatever hooks finished, not the previous run's.
    data.pre_results = []

    # The clean marker is saved at FINAL_WRITE (D5). The actual disk write of
    # a Store save made there can only be lost if the shutdown is killed
    # during Stage 3, which then correctly leaves this shutting_down marker.
    try:
        await data.store.async_save(
            _shutdown_marker(
                PHASE_SHUTTING_DOWN, dt_util.utcnow(), [], boot_timestamp
            )
        )
    except Exception:  # noqa: BLE001 - a failing save must not skip the hooks
        LOG.exception(
            "Restart Hooks: could not save the shutdown marker; hooks still run"
        )

    @callback
    def _save_clean_marker(_event: Event) -> None:
        hass.async_create_task(
            data.store.async_save(
                _shutdown_marker(
                    PHASE_CLEAN, dt_util.utcnow(), data.pre_results, boot_timestamp
                )
            )
        )

    entry.async_on_unload(
        _listen_once(hass, EVENT_HOMEASSISTANT_FINAL_WRITE, _save_clean_marker)
    )

    # Results are appended to data.pre_results as each hook ends, and persisted
    # by the FINAL_WRITE listener above (D5).
    await async_run_hooks(
        hass,
        pre_scripts,
        per_hook_timeout=per_hook_timeout,
        total_timeout=total_timeout,
        progress=data.pre_results.append,
    )
