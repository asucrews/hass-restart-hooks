"""Persistent shutdown marker for the Restart Hooks integration.

The marker is the only state that crosses a restart. The clean marker is the
only shutdown write (D13), saved at FINAL_WRITE; a crash, kill or power loss
before that leaves the ``running`` marker behind, which always means unclean.
Outstanding hook failures travel in the marker too, so they are re-raised
after every restart (D14).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import STORAGE_KEY, STORAGE_VERSION


@dataclass
class ShutdownMarker:
    """What the previous shutdown (or the running session) left behind.

    ``outstanding`` maps ``"<pre|post>:<hook ref>"`` to the last failing
    result for hooks that never ran ok since (D14). Failures live here, not
    only in the issue registry, so they are re-raised after every restart.
    """

    phase: str
    at: str | None = None
    version: str | None = None
    boot_timestamp: str | None = None
    pre_results: list[dict[str, Any]] = field(default_factory=list)
    post_results: list[dict[str, Any]] = field(default_factory=list)
    outstanding: dict[str, dict[str, Any]] = field(default_factory=dict)


class RestartHooksStore(Store[dict[str, Any]]):
    """Load and save the shutdown marker via Home Assistant's storage helper."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Create the store wrapper."""
        super().__init__(hass, STORAGE_VERSION, STORAGE_KEY)

    async def _async_migrate_func(
        self,
        old_major_version: int,  # noqa: ARG002 - signature required by Store
        old_minor_version: int,  # noqa: ARG002 - signature required by Store
        old_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Migrate a v1 marker to v2: default the fields v1 never wrote."""
        data = dict(old_data)
        data.setdefault("at", None)
        data.setdefault("version", None)
        data.setdefault("boot_timestamp", None)
        data.setdefault("pre_results", [])
        data.setdefault("post_results", [])
        data.setdefault("outstanding", {})
        return data

    async def async_load(self) -> ShutdownMarker | None:  # type: ignore[override]
        """Load the marker, or None when nothing was stored yet."""
        data = await super().async_load()
        if not isinstance(data, dict):
            return None
        return ShutdownMarker(
            phase=str(data.get("phase", "")),
            at=data.get("at"),
            version=data.get("version"),
            boot_timestamp=data.get("boot_timestamp"),
            pre_results=list(data.get("pre_results") or []),
            post_results=list(data.get("post_results") or []),
            outstanding=dict(data.get("outstanding") or {}),
        )

    async def async_save(
        self, marker: ShutdownMarker | dict[str, Any]
    ) -> None:
        """Persist the marker, or the raw dict Home Assistant saves after migration."""
        if isinstance(marker, ShutdownMarker):
            marker = asdict(marker)
        await super().async_save(marker)
