"""Integration tests for the Stage 1 shutdown path (D3-D5, V1)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any
from unittest.mock import patch

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    Event,
    HomeAssistant,
    callback,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.restart_hooks import _async_shutdown_job
from custom_components.restart_hooks.const import (
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DOMAIN,
    PHASE_CLEAN,
    PHASE_SHUTTING_DOWN,
)
from custom_components.restart_hooks.store import RestartHooksStore


async def _setup_entry(
    hass: HomeAssistant, options: dict[str, Any]
) -> MockConfigEntry:
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_pre": {
                    "sequence": [
                        {"event": "pre_ran", "event_data": {"n": 1}},
                    ]
                },
                "probe_slow": {
                    "sequence": [
                        {"delay": {"seconds": 30}},
                        {"event": "pre_ran", "event_data": {"n": "slow"}},
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _shutdown_job_names(hass: HomeAssistant) -> list[str]:
    """Return the names of the registered Stage 1 shutdown jobs."""
    return [getattr(job.job, "name", "") for job in hass._shutdown_jobs]


async def test_shutdown_job_registered(hass: HomeAssistant) -> None:
    """Setup registers the Stage 1 shutdown job (not a STOP listener)."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert entry is not None
    assert "restart_hooks_shutdown" in _shutdown_job_names(hass)


async def test_reload_keeps_single_shutdown_job(hass: HomeAssistant) -> None:
    """A reload replaces the shutdown job instead of adding a second one."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert _shutdown_job_names(hass).count("restart_hooks_shutdown") == 1
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _shutdown_job_names(hass).count("restart_hooks_shutdown") == 1


async def test_unload_removes_shutdown_job(hass: HomeAssistant) -> None:
    """Unloading the entry removes its shutdown job."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert "restart_hooks_shutdown" in _shutdown_job_names(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert "restart_hooks_shutdown" not in _shutdown_job_names(hass)


async def test_reload_runs_hooks_once(hass: HomeAssistant) -> None:
    """After a reload the hooks run exactly once, not once per setup."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert events == [{"n": 1}]


async def test_pre_hooks_run_and_clean_marker_saved_at_final_write(
    hass: HomeAssistant,
) -> None:
    """Pre hooks run in Stage 1; the clean marker lands at FINAL_WRITE."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_pre"],
            CONF_PRE_HOOK_TIMEOUT: 10,
            CONF_PRE_TOTAL_TIMEOUT: 15,
        },
    )
    with patch(
        "custom_components.restart_hooks._async_boot_timestamp",
        return_value="boot-1",
    ):
        await _async_shutdown_job(hass, entry)
        await hass.async_block_till_done()
        # Stage 1 wrote the shutting_down marker and ran the hook.
        assert events == [{"n": 1}]
        assert entry.runtime_data.pre_results == [
            {"script": "script.probe_pre", "status": "ok"}
        ]
        mid = await RestartHooksStore(hass).async_load()
        assert mid is not None
        assert mid.phase == PHASE_SHUTTING_DOWN

        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()

    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_CLEAN
    assert stored.version == HA_VERSION
    assert stored.boot_timestamp == "boot-1"
    assert stored.pre_results == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_failed_pre_hook_recorded_for_next_startup(
    hass: HomeAssistant,
) -> None:
    """A failing pre hook is recorded in the results saved at FINAL_WRITE."""
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_missing", "script.probe_pre"],
            CONF_PRE_HOOK_TIMEOUT: 10,
            CONF_PRE_TOTAL_TIMEOUT: 15,
        },
    )
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_CLEAN
    assert [result["status"] for result in stored.pre_results] == ["error", "ok"]


async def test_cancelled_job_keeps_partial_results(
    hass: HomeAssistant,
) -> None:
    """A cancelled shutdown job keeps finished hooks, not stale results."""
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_pre", "script.probe_slow"],
            CONF_PRE_HOOK_TIMEOUT: 60,
            CONF_PRE_TOTAL_TIMEOUT: 60,
        },
    )
    data = entry.runtime_data
    data.pre_results = [{"script": "script.stale", "status": "ok"}]
    task = hass.async_create_task(_async_shutdown_job(hass, entry))
    for _ in range(200):
        if len(data.pre_results) == 1:
            break
        await asyncio.sleep(0.05)
    assert len(data.pre_results) == 1
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()
    assert data.pre_results == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_save_failure_still_runs_hooks(hass: HomeAssistant) -> None:
    """A failing Store save must not skip the pre hooks."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    with patch.object(
        entry.runtime_data.store,
        "async_save",
        side_effect=OSError("disk full"),
    ):
        await _async_shutdown_job(hass, entry)
        await hass.async_block_till_done()
    assert entry.runtime_data.pre_results == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_real_stop_runs_hooks_and_saves_clean(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """End to end: a real hass.async_stop runs the hooks and saves clean."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await hass.async_start()
    await hass.async_block_till_done()
    await hass.async_stop()
    assert events == [{"n": 1}]
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"
    assert stored["pre_results"] == [
        {"script": "script.probe_pre", "status": "ok"}
    ]
