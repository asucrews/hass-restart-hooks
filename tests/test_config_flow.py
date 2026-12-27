"""Tests for the config flow and options flow (U2, D15)."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.restart_hooks.const import (
    CONF_POST_HOOK_TIMEOUT,
    CONF_POST_SCRIPTS,
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DOMAIN,
)


async def test_single_entry(hass: HomeAssistant) -> None:
    """The user flow creates the single entry; a second one aborts."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == "form"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    assert result["title"] == "Restart Hooks"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


async def test_options_flow(hass: HomeAssistant) -> None:
    """The options flow stores ordered scripts and timeouts."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, unique_id=DOMAIN, title="Restart Hooks"
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"

    data: dict[str, Any] = {
        CONF_PRE_SCRIPTS: ["script.probe_one", "script.probe_two"],
        CONF_POST_SCRIPTS: ["script.probe_post"],
        CONF_PRE_HOOK_TIMEOUT: 8,
        CONF_PRE_TOTAL_TIMEOUT: 12,
        CONF_POST_HOOK_TIMEOUT: 60,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=data
    )
    assert result["type"] == "create_entry"
    assert result["data"] == data


async def test_options_flow_accepts_empty_hooks(hass: HomeAssistant) -> None:
    """Options with no hooks save, so the last hook can be removed (N1)."""
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, unique_id=DOMAIN, title="Restart Hooks"
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={}
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_PRE_SCRIPTS] == []
    assert result["data"][CONF_POST_SCRIPTS] == []
    # Explicit empty lists also save: clearing a selection keeps [].
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_PRE_SCRIPTS: [], CONF_POST_SCRIPTS: []},
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_PRE_SCRIPTS] == []
    assert result["data"][CONF_POST_SCRIPTS] == []


def _form_defaults(result: dict[str, Any], key: str) -> Any:
    """Return the default shown for one options-form field."""
    import voluptuous as vol

    for field_key in result["data_schema"].schema:
        if isinstance(field_key, vol.Optional) and field_key.schema == key:
            default = field_key.default
            return default() if callable(default) else default
    raise AssertionError(f"no field for {key}")


async def test_options_form_shows_entity_ids(hass: HomeAssistant) -> None:
    """N3: the form converts stored registry ids back to entity ids."""
    assert await async_setup_component(
        hass,
        "script",
        {"script": {"probe_one": {"sequence": [{"delay": {"seconds": 1}}]}}},
    )
    await hass.async_block_till_done()
    registry_id = er.async_get(hass).async_get("script.probe_one").id
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={CONF_PRE_SCRIPTS: [registry_id]},
        unique_id=DOMAIN,
        title="Restart Hooks",
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    assert _form_defaults(result, CONF_PRE_SCRIPTS) == ["script.probe_one"]
    # Saving converts back to registry ids (round trip).
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_PRE_SCRIPTS: ["script.probe_one"]},
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_PRE_SCRIPTS] == [registry_id]


async def test_options_flow_stores_registry_ids(hass: HomeAssistant) -> None:
    """D15: selected scripts are stored by entity registry id, not entity id."""
    assert await async_setup_component(
        hass,
        "script",
        {"script": {"probe_one": {"sequence": [{"delay": {"seconds": 1}}]}}},
    )
    await hass.async_block_till_done()
    registry_entry = er.async_get(hass).async_get("script.probe_one")
    assert registry_entry is not None
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, unique_id=DOMAIN, title="Restart Hooks"
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_PRE_SCRIPTS: ["script.probe_one"]},
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_PRE_SCRIPTS] == [registry_entry.id]
