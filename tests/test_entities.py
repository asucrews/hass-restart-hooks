"""Tests for the Restart Hooks status entities (Allowed visible changes, V1)."""

from __future__ import annotations

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.restart_hooks.const import DOMAIN, PHASE_CLEAN
from custom_components.restart_hooks.store import RestartHooksStore, ShutdownMarker


async def _setup_entry(
    hass: HomeAssistant,
    marker: ShutdownMarker | None = None,
) -> MockConfigEntry:
    if marker is not None:
        await RestartHooksStore(hass).async_save(marker)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_first_install_entity_states(hass: HomeAssistant) -> None:
    """Fresh install: first_start with unknown clean and hook statuses."""
    await _setup_entry(hass)
    assert hass.states.get("sensor.restart_hooks_last_restart_reason") is not None
    assert (
        hass.states.get("sensor.restart_hooks_last_restart_reason").state
        == "first_start"
    )
    assert (
        hass.states.get("binary_sensor.restart_hooks_last_shutdown_clean").state
        == "unknown"
    )
    assert (
        hass.states.get("sensor.restart_hooks_last_pre_hook_status").state
        == "unknown"
    )
    assert (
        hass.states.get("sensor.restart_hooks_last_post_hook_status").state
        == "unknown"
    )


async def test_status_entities_follow_results(hass: HomeAssistant) -> None:
    """Hook statuses aggregate the stored results."""
    marker = ShutdownMarker(
        phase=PHASE_CLEAN,
        at="2026-01-01T00:00:00+00:00",
        version=HA_VERSION,
        boot_timestamp=None,
        pre_results=[
            {"script": "script.probe_one", "status": "ok"},
            {"script": "script.probe_two", "status": "timeout"},
        ],
    )
    await _setup_entry(hass, marker)
    assert hass.states.get("sensor.restart_hooks_last_restart_reason").state in (
        "restart",
        "restart_or_reboot",
    )
    assert (
        hass.states.get("binary_sensor.restart_hooks_last_shutdown_clean").state
        == "on"
    )
    assert (
        hass.states.get("sensor.restart_hooks_last_pre_hook_status").state
        == "failed"
    )
