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
    Event,
    HassJob,
    HomeAssistant,
    callback,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DEFAULT_PRE_HOOK_TIMEOUT,
    DEFAULT_PRE_TOTAL_TIMEOUT,
    PHASE_CLEAN,
    PHASE_RUNNING,
    PHASE_SHUTTING_DOWN,
    PLATFORMS,
)
from .const import DOMAIN as DOMAIN
from .runner import async_run_hooks
from .startup import async_schedule_startup, determine_reason
from .store import RestartHooksStore, ShutdownMarker

LOG = logging.getLogger(__name__)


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


async def async_setup_entry(hass: HomeAssistant, entry: RestartHooksConfigEntry) -> bool:
    """Set up Restart Hooks from a config entry."""
    store = RestartHooksStore(hass)
    marker = await store.async_load()
    data = RestartHooksData(store=store, marker=marker)
    entry.runtime_data = data
    boot_timestamp = _async_boot_timestamp(hass)
    data.reason, data.clean = determine_reason(marker, HA_VERSION, boot_timestamp)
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
    async_schedule_startup(hass, entry)
    hass.async_add_shutdown_job(
        HassJob(_async_shutdown_job, "restart_hooks_shutdown"), hass, entry
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: RestartHooksConfigEntry
) -> bool:
    """Unload a Restart Hooks config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _timeout_option(
    options: dict[str, Any], key: str, default: float
) -> float:
    """Return a timeout option as a positive float."""
    try:
        value = float(options.get(key, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _async_boot_timestamp(hass: HomeAssistant) -> str | None:
    """Return the Supervisor host boot timestamp, or None when unknown."""
    try:
        from homeassistant.components.hassio import exceptions as hassio_exceptions
        from homeassistant.components.hassio.coordinator import get_host_info
    except ImportError:
        # Very old Home Assistant without the hassio helpers.
        return None
    try:
        info = get_host_info(hass)
    except hassio_exceptions.HassioNotReadyError:
        # Supervisor data not cached yet (normal early in startup); the
        # STARTED handler retries once.
        return None
    except Exception:  # noqa: BLE001 - any other hassio failure is also unknown
        return None
    if not isinstance(info, dict):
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
        options, CONF_PRE_HOOK_TIMEOUT, DEFAULT_PRE_HOOK_TIMEOUT
    )
    total_timeout = _timeout_option(
        options, CONF_PRE_TOTAL_TIMEOUT, DEFAULT_PRE_TOTAL_TIMEOUT
    )
    boot_timestamp = _async_boot_timestamp(hass)

    # The clean marker is saved at FINAL_WRITE (D5). The actual disk write of
    # a Store save made there can only be lost if the shutdown is killed
    # during Stage 3, which then correctly leaves this shutting_down marker.
    await data.store.async_save(
        _shutdown_marker(PHASE_SHUTTING_DOWN, dt_util.utcnow(), [], boot_timestamp)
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

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_FINAL_WRITE, _save_clean_marker)

    # Results are persisted by the FINAL_WRITE listener above (D5).
    data.pre_results = await async_run_hooks(
        hass,
        pre_scripts,
        per_hook_timeout=per_hook_timeout,
        total_timeout=total_timeout,
    )
