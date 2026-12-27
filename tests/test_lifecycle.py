"""Lifecycle serialization tests (round 5: S1 owner/lock, S2 per-hook gate).

Each test mirrors a reviewer reproduction and fails without the fix:
entry removal mid-run must stop later hooks (P1); a rename gap must keep
the failure (P2); a mid-run disable must skip the hook in both dispatches
(P3); a reload during shutdown must keep the FINAL_WRITE write (P4); and a
Store write finishing after removal must self-clean instead of persisting
(P5).
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.script import ScriptEntity
from homeassistant.core import (
    CoreState,
    Event,
    HassJob,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component

from custom_components.restart_hooks import _owner
from custom_components.restart_hooks import startup as rh_startup
from custom_components.restart_hooks.const import (
    CONF_POST_SCRIPTS,
    CONF_PRE_SCRIPTS,
)
from custom_components.restart_hooks.store import RestartHooksStore
from tests import test_startup as su
from tests.test_shutdown import CONFIRM_TAIL

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

# The test harness mocks Store._async_write_data (memory dict, no executor).
# The P5 test restores the real write path so the executor write can be
# held mid-flight. Captured at import: fixtures are not active yet.
_REAL_WRITE_DATA = Store._async_write_data
_REAL_REMOVE = Store.async_remove


async def test_second_pre_hook_does_not_start_after_removal(
    hass: HomeAssistant,
) -> None:
    """P1: removing the entry mid-run stops the second pre hook."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data["id"])

    hass.bus.async_listen("pre_probe", _record)
    config = {
        "script": {
            "first": {
                "sequence": [
                    {"event": "pre_probe", "event_data": {"id": 1}},
                    {"delay": {"milliseconds": 450}},
                    *CONFIRM_TAIL,
                ]
            },
            "second": {
                "sequence": [
                    {"event": "pre_probe", "event_data": {"id": 2}},
                    *CONFIRM_TAIL,
                ]
            },
        }
    }
    assert await async_setup_component(hass, "script", config)
    await hass.async_block_till_done()
    entry = await su._setup_entry(
        hass, {CONF_PRE_SCRIPTS: ["script.first", "script.second"]}
    )
    await hass.async_start()
    await hass.async_block_till_done()
    stop = hass.async_create_task(hass.async_stop())
    await asyncio.sleep(0.1)
    await hass.config_entries.async_remove(entry.entry_id)
    assert events == [1]
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    await stop
    assert events == [1]


async def test_rename_gap_keeps_outstanding_failure(hass: HomeAssistant) -> None:
    """P2: a rename while the new state is absent keeps the failure.

    The gate is registry-only, never the state machine: the script service
    still exists through the gap, so the hook must not be pruned.
    """
    ref = await su._setup_fail_script(hass)
    hass.set_state(CoreState.starting)
    key = f"pre:{ref}"
    seed = su._clean_marker(
        outstanding={
            key: {
                "script": "script.probe_fail",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            }
        }
    )
    entry = await su._setup_entry(hass, {CONF_PRE_SCRIPTS: [ref]}, marker=seed)
    added = ScriptEntity.async_added_to_hass
    adding = asyncio.Event()
    release = asyncio.Event()

    async def _hold(self: ScriptEntity) -> None:
        await added(self)
        adding.set()
        await asyncio.wait_for(release.wait(), 4)

    async def _at_ready(starting_hass: HomeAssistant) -> None:
        er.async_get(starting_hass).async_update_entity(
            "script.probe_fail", new_entity_id="script.renamed"
        )
        await asyncio.wait_for(adding.wait(), 3)
        assert starting_hass.services.has_service("script", "probe_fail")
        assert starting_hass.states.get("script.renamed") is None
        return None

    with (
        patch.object(ScriptEntity, "async_added_to_hass", _hold),
        patch.object(
            rh_startup, "_async_boot_timestamp_ready", _at_ready
        ),
    ):
        start = asyncio.create_task(hass.async_start())
        try:
            await asyncio.wait_for(adding.wait(), 3)
            await entry.runtime_data.startup_task
        finally:
            release.set()
        await start
        await hass.async_block_till_done()
    assert er.async_get(hass).async_get("script.renamed").id == ref
    assert hass.states.is_state("script.renamed", "off")
    assert key in entry.runtime_data.outstanding
    marker = await RestartHooksStore(hass).async_load()
    assert marker is not None
    assert key in marker.outstanding


@pytest.mark.parametrize("phase", ["pre", "post"])
async def test_disable_between_skips_second_hook(
    hass: HomeAssistant, phase: str
) -> None:
    """P3: disabling the second hook mid-run skips it in both dispatches.

    The seeded failure for the disabled hook is dropped, never re-recorded.
    """
    config = {
        "script": {
            "first": {
                "sequence": [
                    {"event": "started_first"},
                    {"delay": {"milliseconds": 400}},
                    *CONFIRM_TAIL,
                ]
            },
            "second": {"sequence": CONFIRM_TAIL},
        }
    }
    assert await async_setup_component(hass, "script", config)
    await hass.async_block_till_done()
    hass.set_state(CoreState.starting)
    key = CONF_PRE_SCRIPTS if phase == "pre" else CONF_POST_SCRIPTS
    registry = er.async_get(hass)
    second_entry = registry.async_get("script.second")
    assert second_entry is not None
    seed = su._clean_marker(
        outstanding={
            f"{phase}:{second_entry.id}": {
                "script": "script.second",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            }
        }
    )
    await RestartHooksStore(hass).async_save(seed)
    entry = await su._setup_entry(hass, {key: ["script.first", "script.second"]})

    @callback
    def _disable(_event: Event) -> None:
        er.async_get(hass).async_update_entity(
            "script.second", disabled_by=er.RegistryEntryDisabler.USER
        )

    hass.bus.async_listen("started_first", _disable)
    await hass.async_start()
    await hass.async_block_till_done()
    # block_till_done does not reliably wait for the entry background
    # task: await the startup sequence itself.
    startup_task = entry.runtime_data.startup_task
    if startup_task is not None:
        await asyncio.wait_for(startup_task, 30)
    await hass.async_block_till_done()
    if phase == "pre":
        await hass.async_stop()
        await hass.async_block_till_done()
    marker = await RestartHooksStore(hass).async_load()
    assert marker is not None
    assert not marker.outstanding


async def test_reload_during_shutdown_keeps_final_write(
    hass: HomeAssistant,
) -> None:
    """P4: a reload during shutdown keeps the FINAL_WRITE write.

    The pending listener lives in the hass-level owner and survives the
    reload, so the clean marker (with the pre failure) is still written.
    """
    ref = await su._setup_fail_script(hass)
    entry = await su._setup_entry(hass, {CONF_PRE_SCRIPTS: [ref]})
    await hass.async_start()
    await hass.async_block_till_done()
    events: list[Any] = []

    async def _other_job() -> None:
        await asyncio.sleep(0.1)
        assert _owner(hass).shutdown_future is not None
        assert _owner(hass).shutdown_future.done()
        events.append(
            (hass.state, list(entry.runtime_data.pre_results))
        )
        events.append(await hass.config_entries.async_reload(entry.entry_id))

    hass.async_add_shutdown_job(HassJob(_other_job))
    await hass.async_stop()
    assert events[-1] is True
    marker = await RestartHooksStore(hass).async_load()
    assert marker is not None
    assert marker.phase == "clean"
    assert marker.pre_results == [
        {"script": "script.probe_fail", "status": "no_confirmation",
         "error": "no confirmation"}
    ]
    assert set(marker.outstanding) == {f"pre:{ref}"}


async def test_delayed_executor_write_self_cleans_after_removal(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """P5: a Store write finishing after removal unlinks instead of keeping.

    The executor write is held while the entry is removed; when it
    completes, the inner write drops what it just wrote, and removal's own
    unlink wins either way.
    """
    config = {
        "script": {
            "first": {
                "sequence": [
                    {"variables": {"hook_result": {"ok": False}}},
                    {"stop": "done", "response_variable": "hook_result"},
                ]
            },
            "second": {"sequence": [{"delay": {"seconds": 30}}]},
        }
    }
    assert await async_setup_component(hass, "script", config)
    await hass.async_block_till_done()
    hass.set_state(CoreState.starting)
    entry = await su._setup_entry(
        hass, {CONF_POST_SCRIPTS: ["script.first", "script.second"]}
    )
    data = entry.runtime_data
    store = data.store
    file = tmp_path / "data"
    gate = asyncio.Event()
    release = threading.Event()
    finish = asyncio.Event()
    original = store._write_prepared_data

    def _disk(mode: Any, body: Any) -> None:
        if "script.first" in str(body):
            hass.loop.call_soon_threadsafe(gate.set)
            release.wait(5)
        original(mode, body)
        if "script.first" in str(body):
            hass.loop.call_soon_threadsafe(finish.set)

    def _tmp_path(_store: RestartHooksStore) -> str:
        return str(file)

    with (
        # The removal path builds a fresh store, so the file override must
        # hold for every instance, not just this one.
        patch.object(RestartHooksStore, "path", property(_tmp_path)),
        # Restore the real write/remove path (the harness mocks it away).
        patch.object(RestartHooksStore, "_async_write_data", _REAL_WRITE_DATA),
        patch.object(RestartHooksStore, "async_remove", _REAL_REMOVE),
        patch.object(store, "_write_prepared_data", _disk),
    ):
        await hass.async_start()
        await asyncio.wait_for(gate.wait(), 5)
        try:
            await hass.config_entries.async_remove(entry.entry_id)
            assert not file.exists()
        finally:
            release.set()
        await asyncio.wait_for(finish.wait(), 5)
        await hass.async_block_till_done()
        assert not file.exists()
