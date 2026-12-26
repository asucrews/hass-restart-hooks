"""Integration tests for the Stage 1 shutdown path (D3-D5, V1)."""

from __future__ import annotations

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
                }
            }
        },
    )
    await hass.async_block_till_done()
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_shutdown_job_registered(hass: HomeAssistant) -> None:
    """Setup registers the Stage 1 shutdown job (not a STOP listener)."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert entry is not None
    names = [getattr(job.job, "name", "") for job in hass._shutdown_jobs]
    assert "restart_hooks_shutdown" in names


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
