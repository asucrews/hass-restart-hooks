"""Shared device and status helpers for Restart Hooks entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .runner import STATUS_OK


def restart_hooks_device_info() -> DeviceInfo:
    """Return the device info for the single Restart Hooks device."""
    return DeviceInfo(
        identifiers={(DOMAIN, "restart_hooks")},
        name="Restart Hooks",
    )


def aggregate_status(results: list[dict]) -> str | None:
    """Aggregate hook results: ok, failed, or None when nothing ran yet."""
    if not results:
        return None
    if all(result.get("status") == STATUS_OK for result in results):
        return "ok"
    return "failed"
