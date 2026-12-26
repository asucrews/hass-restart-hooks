"""Persistent shutdown marker for the Restart Hooks integration.

The marker is the only state that crosses a restart. It is written in Stage 1
of shutdown (which always runs for a graceful shutdown) and updated at
FINAL_WRITE, so a crash, kill or power loss always leaves either no marker or
a ``shutting_down`` marker behind.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import STORAGE_KEY, STORAGE_VERSION


@dataclass
class ShutdownMarker:
    """What the previous shutdown (or the running session) left behind."""

    phase: str
    at: str | None = None
    version: str | None = None
    boot_timestamp: str | None = None
    pre_results: list[dict[str, Any]] = field(default_factory=list)
    post_results: list[dict[str, Any]] = field(default_factory=list)


class RestartHooksStore:
    """Load and save the shutdown marker via Home Assistant's storage helper."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Create the store wrapper."""
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)

    async def async_load(self) -> ShutdownMarker | None:
        """Load the marker, or None when nothing was stored yet."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            return None
        return ShutdownMarker(
            phase=str(data.get("phase", "")),
            at=data.get("at"),
            version=data.get("version"),
            boot_timestamp=data.get("boot_timestamp"),
            pre_results=list(data.get("pre_results") or []),
            post_results=list(data.get("post_results") or []),
        )

    async def async_save(self, marker: ShutdownMarker) -> None:
        """Persist the marker."""
        await self._store.async_save(asdict(marker))

    async def async_remove(self) -> None:
        """Delete the marker, e.g. when the entry is removed."""
        await self._store.async_remove()
