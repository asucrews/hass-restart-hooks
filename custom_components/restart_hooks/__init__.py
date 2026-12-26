"""Restart Hooks integration: run scripts around restarts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN as DOMAIN
from .store import RestartHooksStore, ShutdownMarker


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


type RestartHooksConfigEntry = ConfigEntry[RestartHooksData]


async def async_setup_entry(hass: HomeAssistant, entry: RestartHooksConfigEntry) -> bool:
    """Set up Restart Hooks from a config entry."""
    store = RestartHooksStore(hass)
    entry.runtime_data = RestartHooksData(
        store=store, marker=await store.async_load()
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: RestartHooksConfigEntry,  # noqa: ARG001
) -> bool:
    """Unload a Restart Hooks config entry."""
    return True
