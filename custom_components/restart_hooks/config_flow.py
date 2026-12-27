"""Config flow for the Restart Hooks integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_POST_HOOK_TIMEOUT,
    CONF_POST_SCRIPTS,
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DEFAULT_POST_HOOK_TIMEOUT,
    DEFAULT_PRE_HOOK_TIMEOUT,
    DEFAULT_PRE_TOTAL_TIMEOUT,
    DOMAIN,
    MAX_PRE_HOOK_TIMEOUT,
    MAX_PRE_TOTAL_TIMEOUT,
)


class RestartHooksConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow: a single entry, configured via options."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding the single Restart Hooks entry."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="Restart Hooks", data={})
        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: Any,  # noqa: ARG004
    ) -> RestartHooksOptionsFlow:
        """Return the options flow."""
        return RestartHooksOptionsFlow()


def _registry_ids(
    hass: HomeAssistant, user_input: dict[str, Any]
) -> dict[str, Any]:
    """Store selected scripts by entity registry id (D15).

    The entity selector returns entity ids; registry ids survive renames, so
    the flow converts at save time. Unknown ids are kept as-is.
    """
    registry = er.async_get(hass)
    data = dict(user_input)
    for key in (CONF_PRE_SCRIPTS, CONF_POST_SCRIPTS):
        converted: list[str] = []
        for ref in data.get(key, []):
            entry = registry.async_get(ref)
            converted.append(entry.id if entry is not None else ref)
        data[key] = converted
    return data


def _entity_ids(hass: HomeAssistant, refs: list[str]) -> list[str]:
    """Map stored refs back to current entity ids for the form defaults.

    The options hold registry ids (D15); the entity selector shows entity
    ids, so the form converts back. Unknown refs are kept as-is.
    """
    registry = er.async_get(hass)
    current: list[str] = []
    for ref in refs:
        entity_id = er.async_resolve_entity_id(registry, ref)
        current.append(entity_id if entity_id is not None else ref)
    return current


class RestartHooksOptionsFlow(OptionsFlow):
    """Options flow: ordered pre/post hook scripts and timeouts."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(data=_registry_ids(self.hass, user_input))
        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_PRE_SCRIPTS,
                    default=_entity_ids(
                        self.hass, list(options.get(CONF_PRE_SCRIPTS, []))
                    ),
                ): EntitySelector(
                    EntitySelectorConfig(domain="script", multiple=True)
                ),
                vol.Optional(
                    CONF_POST_SCRIPTS,
                    default=_entity_ids(
                        self.hass, list(options.get(CONF_POST_SCRIPTS, []))
                    ),
                ): EntitySelector(
                    EntitySelectorConfig(domain="script", multiple=True)
                ),
                vol.Optional(
                    CONF_PRE_HOOK_TIMEOUT,
                    default=float(
                        options.get(
                            CONF_PRE_HOOK_TIMEOUT, DEFAULT_PRE_HOOK_TIMEOUT
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=int(MAX_PRE_HOOK_TIMEOUT),
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_PRE_TOTAL_TIMEOUT,
                    default=float(
                        options.get(
                            CONF_PRE_TOTAL_TIMEOUT, DEFAULT_PRE_TOTAL_TIMEOUT
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=int(MAX_PRE_TOTAL_TIMEOUT),
                        step=1,
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_POST_HOOK_TIMEOUT,
                    default=float(
                        options.get(
                            CONF_POST_HOOK_TIMEOUT, DEFAULT_POST_HOOK_TIMEOUT
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=10, max=600, step=10, mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
