"""Binary sensor for the Restart Hooks integration."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import RestartHooksConfigEntry
from .entity import restart_hooks_device_info


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: RestartHooksConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Restart Hooks binary sensor."""
    async_add_entities([LastShutdownCleanBinarySensor(entry)])


class LastShutdownCleanBinarySensor(BinarySensorEntity):
    """Whether the previous shutdown was clean."""

    _attr_has_entity_name = True
    _attr_name = "Last shutdown clean"
    _attr_icon = "mdi:power"

    def __init__(self, entry: RestartHooksConfigEntry) -> None:
        """Initialize the binary sensor."""
        self._entry = entry
        self._attr_device_info = restart_hooks_device_info()
        self._attr_unique_id = f"{entry.entry_id}_last_shutdown_clean"

    @callback
    def _async_refresh(self) -> None:
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Register for startup updates."""
        await super().async_added_to_hass()
        self._entry.runtime_data.startup_listeners.append(self._async_refresh)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister startup updates."""
        listeners = self._entry.runtime_data.startup_listeners
        if self._async_refresh in listeners:
            listeners.remove(self._async_refresh)
        await super().async_will_remove_from_hass()

    @property
    def is_on(self) -> bool | None:
        """Return True when the previous shutdown was clean."""
        return self._entry.runtime_data.clean
