"""Status sensors for the Restart Hooks integration."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import RestartHooksConfigEntry
from .entity import aggregate_status, restart_hooks_device_info


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001
    entry: RestartHooksConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Restart Hooks sensors."""
    async_add_entities(
        [
            LastRestartReasonSensor(entry),
            LastPreHookStatusSensor(entry),
            LastPostHookStatusSensor(entry),
        ]
    )


class _RestartHooksSensorBase(SensorEntity):
    """Base sensor that refreshes when startup finishes and hooks run."""

    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialize the sensor."""
        self._entry = entry
        self._attr_device_info = restart_hooks_device_info()
        self._attr_unique_id = f"{entry.entry_id}_{self._key}"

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


class LastRestartReasonSensor(_RestartHooksSensorBase):
    """Why Home Assistant last restarted."""

    _key = "last_restart_reason"
    _attr_name = "Last restart reason"
    _attr_icon = "mdi:restart"

    @property
    def native_value(self) -> str | None:
        """Return the restart reason."""
        return self._entry.runtime_data.reason


class LastPreHookStatusSensor(_RestartHooksSensorBase):
    """Aggregate status of the last pre-restart hook run."""

    _key = "last_pre_hook_status"
    _attr_name = "Last pre-restart hooks status"
    _attr_icon = "mdi:script-text-play"

    @property
    def native_value(self) -> str | None:
        """Return ok, failed, or unknown when nothing ran yet."""
        return aggregate_status(self._entry.runtime_data.pre_results)


class LastPostHookStatusSensor(_RestartHooksSensorBase):
    """Aggregate status of the last post-startup hook run."""

    _key = "last_post_hook_status"
    _attr_name = "Last post-startup hooks status"
    _attr_icon = "mdi:script-text-play"

    @property
    def native_value(self) -> str | None:
        """Return ok, failed, or unknown when nothing ran yet."""
        return aggregate_status(self._entry.runtime_data.post_results)
