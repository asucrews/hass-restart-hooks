"""Lifecycle serialization tests (rounds 5-6: owner/lock, gates, R1-R4).

Each test mirrors a reviewer reproduction and fails without the fix:
entry removal mid-run must stop later hooks (P1); a rename gap must keep
the failure (P2); a mid-run disable must skip the hook in both dispatches
(P3); a reload during shutdown must keep the FINAL_WRITE write (P4); a
Store write finishing after removal must self-clean instead of persisting
(P5); a hook that disables or unloads the entry stops later hooks (R1);
a replacement entry created during removal stays not-ready (R2); a stale
write never overwrites the replacement's marker (R3); a rename window
with no service keeps the failure (R4).
"""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.components.script import ScriptEntity
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import (
    CoreState,
    Event,
    HassJob,
    HomeAssistant,
    ServiceRegistry,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.restart_hooks import _owner
from custom_components.restart_hooks import startup as rh_startup
from custom_components.restart_hooks.const import (
    CONF_POST_SCRIPTS,
    CONF_PRE_SCRIPTS,
)
from custom_components.restart_hooks.runner import check_hook_dispatch
from custom_components.restart_hooks.store import RestartHooksStore
from tests import test_startup as su
from tests.test_shutdown import CONFIRM_TAIL

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

# The test harness mocks Store._async_load/_async_write_data (memory dict,
# no executor). The executor-gate tests restore the real load/write path
# so the file and the reads stay consistent. Captured at import: fixtures
# are not active yet.
_REAL_LOAD = Store._async_load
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
        patch.object(RestartHooksStore, "_async_load", _REAL_LOAD),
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


async def _setup_self_action_scripts(hass: HomeAssistant) -> None:
    """Two hooks: the first fires an event then runs a demo service."""
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "first": {
                    "sequence": [
                        {"event": "r6_first"},
                        {"action": "demo.act"},
                        *CONFIRM_TAIL,
                    ]
                },
                "second": {
                    "sequence": [
                        {"event": "r6_second"},
                        *CONFIRM_TAIL,
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()


async def _wait_startup_idle(
    hass: HomeAssistant, data: Any, timeout: float = 15
) -> None:
    """Wait until no entry startup task is pending (reloads reschedule)."""
    async with asyncio.timeout(timeout):
        while True:
            await hass.async_block_till_done()
            task = data.startup_task
            if task is None or task.done():
                return
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("action", ["disable", "unload"])
async def test_self_action_stops_second_pre_hook(
    hass: HomeAssistant, action: str
) -> None:
    """R1: a pre hook that disables/unloads the entry stops the next hook."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.event_type)

    hass.bus.async_listen("r6_first", _record)
    hass.bus.async_listen("r6_second", _record)

    async def _act(_call: Any) -> None:
        if action == "disable":
            await hass.config_entries.async_set_disabled_by(
                entry.entry_id, ConfigEntryDisabler.USER
            )
        else:
            await hass.config_entries.async_unload(entry.entry_id)

    hass.services.async_register("demo", "act", _act)
    await _setup_self_action_scripts(hass)
    entry = await su._setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.first", "script.second"]})
    await hass.async_start()
    await hass.async_block_till_done()
    await hass.async_stop()
    assert events == ["r6_first"]


@pytest.mark.parametrize("action", ["disable", "unload"])
async def test_self_action_stops_second_post_hook(
    hass: HomeAssistant, action: str
) -> None:
    """R1: a post hook that disables/unloads the entry stops the next hook."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.event_type)

    hass.bus.async_listen("r6_first", _record)
    hass.bus.async_listen("r6_second", _record)

    async def _act(_call: Any) -> None:
        if action == "disable":
            await hass.config_entries.async_set_disabled_by(
                entry.entry_id, ConfigEntryDisabler.USER
            )
        else:
            await hass.config_entries.async_unload(entry.entry_id)

    hass.services.async_register("demo", "act", _act)
    await _setup_self_action_scripts(hass)
    hass.set_state(CoreState.starting)
    entry = await su._setup_entry(
        hass, {CONF_POST_SCRIPTS: ["script.first", "script.second"]}
    )
    # The entry object loses runtime_data on unload; the session data
    # object outlives it.
    data = entry.runtime_data
    await hass.async_start()
    await _wait_startup_idle(hass, data)
    assert events == ["r6_first"]


@pytest.mark.parametrize("action", ["disable", "unload"])
async def test_gate_stops_dispatch_for_unusable_entry(
    hass: HomeAssistant, action: str
) -> None:
    """R1: the dispatch gate stops on a disabled or unloaded entry."""
    await _setup_self_action_scripts(hass)
    entry = await su._setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.first"]})
    ref = er.async_get(hass).async_get("script.first").id
    assert await check_hook_dispatch(hass, entry.entry_id, ref) == "ok"
    if action == "disable":
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
    else:
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await check_hook_dispatch(hass, entry.entry_id, ref) != "ok"


async def test_setup_during_removal_stays_not_ready(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """R2: a replacement entry created during removal stays not-ready.

    A held executor write keeps the removal (and its drain) in flight
    while a new entry is created through the real config flow. Its setup
    must fail safe without touching the old state, so HA retries after the
    removal settled.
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
    old_data = entry.runtime_data
    store = old_data.store
    file = tmp_path / "data"
    gate = asyncio.Event()
    release = threading.Event()
    original = store._write_prepared_data

    def _tmp_path(_store: RestartHooksStore) -> str:
        return str(file)

    def _disk(mode: Any, body: Any) -> None:
        if "script.first" in str(body):
            hass.loop.call_soon_threadsafe(gate.set)
            release.wait(8)
        original(mode, body)

    with (
        patch.object(RestartHooksStore, "path", property(_tmp_path)),
        patch.object(RestartHooksStore, "_async_load", _REAL_LOAD),
        patch.object(RestartHooksStore, "_async_write_data", _REAL_WRITE_DATA),
        patch.object(RestartHooksStore, "async_remove", _REAL_REMOVE),
        patch.object(store, "_write_prepared_data", _disk),
    ):
        await hass.async_start()
        await asyncio.wait_for(gate.wait(), 5)
        remove = hass.async_create_task(
            hass.config_entries.async_remove(entry.entry_id)
        )
        try:
            owner = _owner(hass)
            try:
                async with asyncio.timeout(10):
                    # getattr: at pre-R2 code the flag does not exist.
                    while not getattr(owner, "removal_in_progress", False):
                        await asyncio.sleep(0.01)
            except TimeoutError:
                # Pre-R2 code never sets the flag: carry on, and the
                # SETUP_RETRY assert below fails on the real expectation.
                pass
            result = await hass.config_entries.flow.async_init(
                "restart_hooks", context={"source": config_entries.SOURCE_USER}
            )
            assert result["type"] == "form", result
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {}
            )
            assert result["type"] == "create_entry", result
            new = result["result"]
            assert new.state is ConfigEntryState.SETUP_RETRY
            assert getattr(new, "runtime_data", None) is not old_data
        finally:
            release.set()
            await remove
        await hass.async_block_till_done()
        # HA's scheduled retry now sets the replacement up fresh: it never
        # saw the old owner's state.
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=6)
        )
        await hass.async_block_till_done()
        assert new.state is ConfigEntryState.LOADED
        assert new.runtime_data is not old_data
        assert new.runtime_data.reason == "first_start"


async def test_stale_write_never_overwrites_replacement(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """R3: a write held past the drain cannot clobber the re-added entry.

    The executor write is held longer than the 5 s drain: removal completes
    without it, the replacement's setup stays not-ready while it is still
    in flight, and once it lands (self-cleaned) the fresh setup's marker
    has none of the removed entry's failures.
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
    old_data = entry.runtime_data
    store = old_data.store
    file = tmp_path / "data"
    gate = asyncio.Event()
    release = threading.Event()
    finish = asyncio.Event()
    original = store._write_prepared_data

    def _tmp_path(_store: RestartHooksStore) -> str:
        return str(file)

    def _disk(mode: Any, body: Any) -> None:
        if "script.first" in str(body):
            hass.loop.call_soon_threadsafe(gate.set)
            release.wait(8)
        original(mode, body)
        if "script.first" in str(body):
            hass.loop.call_soon_threadsafe(finish.set)

    with (
        patch.object(RestartHooksStore, "path", property(_tmp_path)),
        patch.object(RestartHooksStore, "_async_load", _REAL_LOAD),
        patch.object(RestartHooksStore, "_async_write_data", _REAL_WRITE_DATA),
        patch.object(RestartHooksStore, "async_remove", _REAL_REMOVE),
        patch.object(store, "_write_prepared_data", _disk),
    ):
        from homeassistant.helpers import issue_registry as ir

        from custom_components.restart_hooks.const import DOMAIN

        await hass.async_start()
        await asyncio.wait_for(gate.wait(), 5)
        # The drain (5 s) expires while the write is still held: removal
        # completes, but the file must stay absent.
        await hass.config_entries.async_remove(entry.entry_id)
        assert not file.exists()
        # Re-adding while the stale write is still in flight stays not-ready.
        retry = MockConfigEntry(domain=DOMAIN, data={}, options={})
        retry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(retry.entry_id) is False
        assert retry.state is ConfigEntryState.SETUP_RETRY
        release.set()
        await asyncio.wait_for(finish.wait(), 5)
        await hass.async_block_till_done()
        assert not file.exists()
        # The stale write is done: a fresh entry sets up cleanly with none
        # of the removed entry's failures.
        fresh = MockConfigEntry(domain=DOMAIN, data={}, options={})
        fresh.add_to_hass(hass)
        assert await hass.config_entries.async_setup(fresh.entry_id) is True
        assert fresh.runtime_data is not old_data
        assert fresh.runtime_data.reason == "first_start"
        assert fresh.runtime_data.outstanding == {}
        assert fresh.runtime_data.post_results == []
        assert not [
            key for key in ir.async_get(hass).issues if key[0] == DOMAIN
        ]
        stored = await RestartHooksStore(hass).async_load()
        assert stored is not None
        assert stored.phase == "running"
        assert stored.outstanding == {}


async def test_rename_window_keeps_outstanding_failure(
    hass: HomeAssistant,
) -> None:
    """R4: a rename with the service briefly absent keeps the failure.

    The new entity's add is held open while a running script is renamed, so
    the STARTED prune and the post dispatch both run in the window where the
    registry entry is live and enabled but the service is gone. Neither may
    drop the outstanding failure; the dispatch records an error instead.
    """
    config = {
        "script": {
            "first": {
                "sequence": [
                    {"event": "r6_running"},
                    {"delay": {"seconds": 3}},
                    *CONFIRM_TAIL,
                ]
            }
        }
    }
    assert await async_setup_component(hass, "script", config)
    await hass.async_block_till_done()
    hass.set_state(CoreState.starting)
    registry = er.async_get(hass)
    ref = registry.async_get("script.first").id
    key = f"pre:{ref}"
    seed = su._clean_marker(
        outstanding={
            key: {
                "script": "script.first",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            }
        }
    )
    entry = await su._setup_entry(
        hass,
        {CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=seed,
    )
    real_register = hass.services.async_register
    holding = False
    captured: dict[str, Any] = {}

    def _gate_register(
        _registry: Any, domain: str, service: str, *args: Any, **kwargs: Any
    ) -> None:
        # While holding, drop the script's re-registration: the real
        # unregister already happened, so the service-absent window stays
        # open. Re-registered from the captured call on release.
        if domain == "script" and service == "first" and holding:
            captured["call"] = (domain, service, args, kwargs)
            return None
        return real_register(domain, service, *args, **kwargs)

    async def _at_ready(starting_hass: HomeAssistant) -> None:
        nonlocal holding
        ran = asyncio.Event()

        @callback
        def _seen(_event: Event) -> None:
            ran.set()

        starting_hass.bus.async_listen("r6_running", _seen)
        starting_hass.async_create_task(
            starting_hass.services.async_call("script", "first", {}, blocking=True)
        )
        await asyncio.wait_for(ran.wait(), 5)
        holding = True
        er.async_get(starting_hass).async_update_entity(
            "script.first", new_entity_id="script.changed"
        )
        # Pause in the window where the service is absent: the entry is
        # still the same live, enabled registry id.
        async with asyncio.timeout(5):
            while starting_hass.services.has_service("script", "first"):
                await asyncio.sleep(0)
        changed = er.async_get(starting_hass).async_get("script.changed")
        assert changed is not None and changed.id == ref
        assert not changed.disabled_by
        return None

    def _noop_schema(*_args: Any, **_kwargs: Any) -> None:
        # While the re-register is held, the new entity's add would fail
        # its schema lookup (the real flow re-registers the same
        # unique_id-based service name, then sets its schema). The add must
        # still succeed so the registry entry stays live and enabled.
        return None

    with (
        patch.object(ServiceRegistry, "async_register", _gate_register),
        patch(
            "homeassistant.components.script.async_set_service_schema",
            _noop_schema,
        ),
        patch.object(rh_startup, "_async_boot_timestamp_ready", _at_ready),
    ):
        start = asyncio.create_task(hass.async_start())
        try:
            # Wait for the post dispatch to record: by then the prune and
            # the dispatch both ran inside the held-open window. (Polling
            # the background task object itself is unreliable: eager start
            # can run the synchronous prefix before it is stored.)
            async with asyncio.timeout(30):
                while not entry.runtime_data.post_results:
                    await asyncio.sleep(0.01)
        finally:
            holding = False
            if "call" in captured:
                domain, service, args, kwargs = captured["call"]
                real_register(domain, service, *args, **kwargs)
        await start
        await hass.async_block_till_done()
    assert er.async_get(hass).async_get("script.changed").id == ref
    assert hass.states.is_state("script.changed", "off")
    assert key in entry.runtime_data.outstanding
    post_key = f"post:{ref}"
    assert entry.runtime_data.outstanding[post_key]["status"] == "error"
    marker = await RestartHooksStore(hass).async_load()
    assert marker is not None
    assert key in marker.outstanding
    assert post_key in marker.outstanding
