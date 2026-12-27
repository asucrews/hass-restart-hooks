"""Tests for the shutdown marker store (V1)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from custom_components.restart_hooks.const import PHASE_CLEAN, PHASE_SHUTTING_DOWN
from custom_components.restart_hooks.store import RestartHooksStore, ShutdownMarker


async def test_roundtrip(hass: HomeAssistant) -> None:
    """What is saved is what is loaded, including hook results."""
    store = RestartHooksStore(hass)
    assert await store.async_load() is None
    marker = ShutdownMarker(
        phase=PHASE_SHUTTING_DOWN,
        at="2026-01-01T00:00:00+00:00",
        version="2026.2.3",
        boot_timestamp="boot-1",
        pre_results=[{"script": "script.probe_one", "status": "ok"}],
    )
    await store.async_save(marker)
    loaded = await store.async_load()
    assert loaded == marker


async def test_overwrite(hass: HomeAssistant) -> None:
    """A later save replaces the marker (shutting_down -> clean)."""
    store = RestartHooksStore(hass)
    await store.async_save(ShutdownMarker(phase=PHASE_SHUTTING_DOWN))
    await store.async_save(
        ShutdownMarker(phase=PHASE_CLEAN, version="2026.2.3")
    )
    loaded = await store.async_load()
    assert loaded is not None
    assert loaded.phase == PHASE_CLEAN
    assert loaded.version == "2026.2.3"
