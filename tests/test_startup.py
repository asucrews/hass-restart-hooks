"""Integration tests for startup: reason, event and post hooks (D5-D7, V1)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.hassio.exceptions import HassioNotReadyError
from homeassistant.config import async_hass_config_yaml
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import (
    EVENT_HOMEASSISTANT_STARTED,
    CoreState,
    Event,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    patch_yaml_files,
)

from custom_components.restart_hooks import _OWNER_KEY, _async_boot_timestamp
from custom_components.restart_hooks.const import (
    CONF_POST_SCRIPTS,
    CONF_PRE_SCRIPTS,
    DOMAIN,
    EVENT_RESTART_HOOKS_STARTED,
    PHASE_CLEAN,
    PHASE_RUNNING,
)
from custom_components.restart_hooks.issues import prune_outstanding
from custom_components.restart_hooks.runner import (
    _async_script_config_keys,
    classify_hook_ref,
)
from custom_components.restart_hooks.startup import _async_boot_timestamp_ready
from custom_components.restart_hooks.store import RestartHooksStore, ShutdownMarker

POST_EVENTS: list[dict[str, Any]] = []


async def _setup_fail_script(hass: HomeAssistant) -> str:
    """Set up a hook script that answers with ok:false (no_confirmation)."""
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_fail": {
                    "sequence": [
                        {"variables": {"hook_result": {"ok": False}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                }
            }
        },
    )
    await hass.async_block_till_done()
    entry = er.async_get(hass).async_get("script.probe_fail")
    assert entry is not None
    return entry.id


async def _setup_post_script(hass: HomeAssistant) -> None:
    """Set up a post hook that reports the variables it received."""
    POST_EVENTS.clear()

    @callback
    def _record(event: Event) -> None:
        POST_EVENTS.append(dict(event.data))

    hass.bus.async_listen("post_ran", _record)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_post": {
                    "sequence": [
                        {
                            "event": "post_ran",
                            "event_data": {
                                "reason": "{{ reason }}",
                                "clean": "{{ clean }}",
                                "previous_version": "{{ previous_version }}",
                            },
                        },
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                }
            }
        },
    )
    await hass.async_block_till_done()


async def _setup_entry(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    marker: ShutdownMarker | None = None,
) -> MockConfigEntry:
    if marker is not None:
        await RestartHooksStore(hass).async_save(marker)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def test_boot_timestamp_unknown_when_supervisor_not_ready(
    hass: HomeAssistant,
) -> None:
    """HassioNotReadyError (F2) and None both mean unknown boot time."""
    with patch(
        "homeassistant.components.hassio.coordinator.get_host_info",
        side_effect=HassioNotReadyError,
    ):
        assert _async_boot_timestamp(hass) is None
    with patch(
        "homeassistant.components.hassio.coordinator.get_host_info",
        return_value=None,
    ):
        assert _async_boot_timestamp(hass) is None
    with patch(
        "homeassistant.components.hassio.coordinator.get_host_info",
        return_value={"boot_timestamp": "boot-9"},
    ):
        assert _async_boot_timestamp(hass) == "boot-9"


async def test_boot_timestamp_no_wait_without_supervisor(
    hass: HomeAssistant,
) -> None:
    """N4: without a Supervisor there is no boot time and no 30 s wait."""
    with patch(
        "custom_components.restart_hooks._async_boot_timestamp",
        return_value=None,
    ) as boot:
        assert await _async_boot_timestamp_ready(hass) is None
        assert boot.call_count == 1


async def test_boot_timestamp_retries_when_supervisor_present(
    hass: HomeAssistant,
) -> None:
    """N4: with a Supervisor, the boot time is retried after STARTED."""
    hass.config.components.add("hassio")
    with (
        patch(
            "custom_components.restart_hooks.startup.BOOT_RETRY_INTERVAL",
            0.01,
        ),
        patch(
            "custom_components.restart_hooks._async_boot_timestamp",
            side_effect=[None, None, "boot-9"],
        ) as boot,
    ):
        assert await _async_boot_timestamp_ready(hass) == "boot-9"
        assert boot.call_count == 3


def _clean_marker(**kwargs: Any) -> ShutdownMarker:
    return ShutdownMarker(
        phase=PHASE_CLEAN,
        at="2026-01-01T00:00:00+00:00",
        version=HA_VERSION,
        boot_timestamp="boot-1",
        **kwargs,
    )


def _write_files(base: Path, files: dict[str, str]) -> None:
    """Write real config files (for !include_dir_named packages)."""
    for name, body in files.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)


async def _await_startup_task(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Wait for the entry's startup background task, if any.

    block_till_done does not wait the task out once it suspends (e.g. on
    the executor config read), so tests asserting on startup-task effects
    (prune, re-raise, post dispatch) must await it directly. No-op when the
    task already finished or was never scheduled.
    """
    await hass.async_block_till_done()
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()


async def test_first_install_reports_first_start_without_issue(
    hass: HomeAssistant,
) -> None:
    """No marker: reason first_start, clean unknown, running marker, no issue."""
    await _setup_post_script(hass)
    entry = await _setup_entry(hass)
    data = entry.runtime_data
    assert data.reason == "first_start"
    assert data.clean is None
    assert data.previous_version is None
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_RUNNING
    assert stored.version == HA_VERSION
    assert ir.async_get(hass).issues.get((DOMAIN, "unclean_shutdown")) is None


async def test_clean_shutdown_same_boot_is_restart(hass: HomeAssistant) -> None:
    """Same version and boot: reason restart, clean on, marker running."""
    await _setup_post_script(hass)
    with patch(
        "custom_components.restart_hooks._async_boot_timestamp",
        return_value="boot-1",
    ):
        entry = await _setup_entry(hass, marker=_clean_marker())
        await hass.async_block_till_done()
    data = entry.runtime_data
    assert data.reason == "restart"
    assert data.clean is True
    assert data.previous_version == HA_VERSION
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_RUNNING


async def test_started_event_and_post_hook_variables(
    hass: HomeAssistant,
) -> None:
    """The event fires with the restart data; post hooks get the same variables."""
    await _setup_post_script(hass)
    started_events: list[dict[str, Any]] = []

    @callback
    def _record_started(event: Event) -> None:
        started_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_RESTART_HOOKS_STARTED, _record_started)
    entry = await _setup_entry(
        hass, options={CONF_POST_SCRIPTS: ["script.probe_post"]}
    )
    await _await_startup_task(hass, entry)
    assert entry.runtime_data.post_results == [
        {"script": "script.probe_post", "status": "ok"}
    ]
    assert len(started_events) == 1
    event_data = started_events[0]
    assert event_data["reason"] == "first_start"
    assert event_data["clean"] is None
    assert event_data["previous_version"] is None
    assert len(POST_EVENTS) == 1
    assert POST_EVENTS[0] == {
        "reason": "first_start",
        "clean": None,
        "previous_version": None,
    }


async def test_pre_results_carried_and_failure_raises_issue(
    hass: HomeAssistant,
) -> None:
    """The shutdown's pre results belong to this startup and failed ones warn.

    Issues come from the outstanding-failures map (D14), not the raw
    results: the shutdown job reconciles each finished hook into the map.
    The issue id uses the stable registry id (B6) and D16 keeps the failure
    because the hook is still configured.
    """
    registry_id = await _setup_fail_script(hass)
    marker = _clean_marker(
        pre_results=[{"script": "script.probe_fail", "status": "timeout"}],
        outstanding={
            "pre:script.probe_fail": {
                "script": "script.probe_fail",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            }
        },
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: ["script.probe_fail"]},
        marker=marker,
    )
    await _await_startup_task(hass, entry)
    assert entry.runtime_data.pre_results == marker.pre_results
    issue = ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}"))
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING


async def test_unclean_shutdown_raises_info_issue(hass: HomeAssistant) -> None:
    """A killed shutdown raises the persistent info issue at startup (U3)."""
    await _setup_post_script(hass)
    marker = ShutdownMarker(
        phase="shutting_down",
        at="2026-01-01T00:00:00+00:00",
        version=HA_VERSION,
        boot_timestamp="boot-1",
    )
    entry = await _setup_entry(hass, marker=marker)
    await _await_startup_task(hass, entry)
    issue = ir.async_get(hass).issues.get((DOMAIN, "unclean_shutdown"))
    assert issue is not None
    # Warning, not info: this Home Assistant release has no info severity.
    assert issue.severity is ir.IssueSeverity.WARNING


async def test_startup_runs_when_already_started(hass: HomeAssistant) -> None:
    """Late setup (state already running) still runs the startup sequence."""
    assert hass.state is not None
    await _setup_post_script(hass)
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [], CONF_POST_SCRIPTS: ["script.probe_post"]},
    )
    await _await_startup_task(hass, entry)
    assert entry.runtime_data.reason is not None
    assert len(POST_EVENTS) == 1
    # Firing STARTED again must not duplicate the run.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert len(POST_EVENTS) == 1


async def test_reload_after_started_logs_no_listener_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Reloading after STARTED fired must not trip the listener remover."""
    hass.set_state(CoreState.starting)
    await _setup_post_script(hass)
    entry = await _setup_entry(hass)
    await hass.async_start()
    await hass.async_block_till_done()
    caplog.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_unload_before_started_removes_listener(
    hass: HomeAssistant,
) -> None:
    """Unloading before STARTED removes the pending STARTED listener."""
    hass.set_state(CoreState.starting)
    before = hass.bus.async_listeners().get("homeassistant_started", 0)
    entry = await _setup_entry(hass)
    assert hass.bus.async_listeners().get("homeassistant_started", 0) == before + 1
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.bus.async_listeners().get("homeassistant_started", 0) == before


async def _setup_overlap_scripts(hass: HomeAssistant) -> list[str]:
    """Set up scripts for the shutdown-during-post-hooks scenario."""
    events: list[str] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data.get("n"))

    hass.bus.async_listen("probe_ev", _record)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "post_wait": {
                    "sequence": [
                        {"event": "probe_ev", "event_data": {"n": "post1_start"}},
                        {"delay": {"seconds": 30}},
                        {"event": "probe_ev", "event_data": {"n": "post1_end"}},
                    ]
                },
                "post_second": {
                    "sequence": [
                        {"event": "probe_ev", "event_data": {"n": "post2_ran"}}
                    ]
                },
                "pre_probe": {
                    "sequence": [
                        {"event": "probe_ev", "event_data": {"n": "pre_ran"}},
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    return events


async def _wait_for_probe(
    events: list[str], name: str, timeout: float = 10.0
) -> None:
    """Wait until a probe event appears."""
    start = time.monotonic()
    while name not in events:
        assert time.monotonic() - start < timeout, f"{name} never ran"
        await asyncio.sleep(0.05)


async def test_shutdown_during_post_hooks_runs_pre_not_post2(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
) -> None:
    """C3/W1: a restart during post hooks cancels them and runs pre hooks.

    Wonder's event-order scenario: post1_start, then pre_ran, and post2
    never runs — post hooks do not continue into shutdown.
    """
    events = await _setup_overlap_scripts(hass)
    hass.set_state(CoreState.starting)
    await _setup_entry(
        hass,
        options={
            CONF_PRE_SCRIPTS: ["script.pre_probe"],
            CONF_POST_SCRIPTS: ["script.post_wait", "script.post_second"],
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()
    await _wait_for_probe(events, "post1_start")
    await hass.async_stop()
    assert events == ["post1_start", "pre_ran"]
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"
    assert stored["pre_results"] == [
        {"script": "script.pre_probe", "status": "ok"}
    ]


async def test_remove_while_post_running_leaves_no_store_file(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
) -> None:
    """C4/W1/W3: removing the entry mid-post-hook stops the startup task.

    No later post hook runs, and the orphaned task cannot recreate the
    store file after removal deleted it.
    """
    events = await _setup_overlap_scripts(hass)
    hass.set_state(CoreState.starting)
    entry = await _setup_entry(
        hass,
        options={
            CONF_POST_SCRIPTS: ["script.post_wait", "script.post_second"]
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()
    await _wait_for_probe(events, "post1_start")
    data_ref = entry.runtime_data
    assert data_ref.startup_task is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert events == ["post1_start"]
    assert "restart_hooks" not in hass_storage
    assert hass.data.get(DOMAIN) is None
    # Let the orphaned script run finish: nothing may recreate the store.
    await hass.services.async_call(
        "script", "turn_off", {"entity_id": "script.post_wait"}, blocking=True
    )
    await asyncio.sleep(0.3)
    await hass.async_block_till_done()
    assert events == ["post1_start"]
    assert "restart_hooks" not in hass_storage


async def test_setup_after_started_runs_startup_exactly_once(
    hass: HomeAssistant,
) -> None:
    """C8: setup after STARTED (listener gone) still runs startup once."""
    hass.set_state(CoreState.starting)
    await _setup_post_script(hass)
    entry = await _setup_entry(
        hass, options={CONF_POST_SCRIPTS: ["script.probe_post"]}
    )
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_start()
    await hass.async_block_till_done()
    assert POST_EVENTS == []
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The startup sequence runs as a background task: block_till_done does
    # not wait it out (it suspends on the executor config read among other
    # things), so await it directly before asserting on its effects.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert len(POST_EVENTS) == 1
    assert entry.runtime_data.post_results == [
        {"script": "script.probe_post", "status": "ok"}
    ]


async def test_pre_failure_flows_from_shutdown_to_next_startup(
    hass: HomeAssistant,
) -> None:
    """D14 end to end: a failing pre hook raises its issue at next startup."""
    registry_id = await _setup_fail_script(hass)
    entry = await _setup_entry(
        hass, options={CONF_PRE_SCRIPTS: ["script.probe_fail"]}
    )
    await hass.async_start()
    await hass.async_block_till_done()
    assert (
        ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}")) is None
    )
    from custom_components.restart_hooks import _async_shutdown_job

    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    hass.bus.async_fire("homeassistant_final_write")
    await hass.async_block_till_done()
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == "clean"
    assert len(stored.outstanding) == 1
    # Next HA session, same disk store: the issue is raised again.
    # A fresh HA session: clear the entry session record and the
    # hass-level lifecycle owner (the shutdown flag must not leak
    # across the simulated restart).
    hass.data.pop(DOMAIN)
    hass.data.pop(_OWNER_KEY)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # Same background-task wait as above: the re-raise happens in the
    # startup task, which block_till_done alone does not wait out.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert entry.runtime_data.reason != "first_start"
    issue = ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}"))
    assert issue is not None


async def test_empty_post_run_keeps_stored_post_results(
    hass: HomeAssistant,
) -> None:
    """N6: a post run with no scripts must not wipe stored post results."""
    marker = _clean_marker(
        post_results=[{"script": "script.probe_post", "status": "ok"}]
    )
    entry = await _setup_entry(hass, marker=marker)
    # No post scripts configured, so the run itself records nothing — but the
    # runtime results loaded at setup and the stored results both survive.
    assert entry.runtime_data.post_results == [
        {"script": "script.probe_post", "status": "ok"}
    ]
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.post_results == [
        {"script": "script.probe_post", "status": "ok"}
    ]


async def _setup_mixed_post_scripts(hass: HomeAssistant) -> None:
    """One failing post hook followed by a slow one (B5 scenario)."""
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "post_fail": {
                    "sequence": [
                        {"variables": {"hook_result": {"ok": False}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
                "post_slow": {
                    "sequence": [
                        {"delay": {"seconds": 30}},
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()


async def test_post_progress_persists_each_completed_hook(
    hass: HomeAssistant,
) -> None:
    """B5: the Store keeps earlier post failures even if a later hook hangs."""
    await _setup_mixed_post_scripts(hass)
    entry = await _setup_entry(
        hass,
        options={CONF_POST_SCRIPTS: ["script.post_fail", "script.post_slow"]},
    )
    # Mid-run milestone: the first hook failed fast and the slow one is still
    # running. Poll the Store because block_till_done does not wait out the
    # suspended startup task; the failure must persist before the run ends.
    stored = None
    for _ in range(300):
        await hass.async_block_till_done()
        stored = await RestartHooksStore(hass).async_load()
        if stored is not None and stored.outstanding:
            break
        await asyncio.sleep(0.1)
    assert stored is not None
    outstanding = stored.outstanding
    assert len(outstanding) == 1
    key = next(iter(outstanding))
    assert key.startswith("post:")
    assert outstanding[key]["status"] == "no_confirmation"
    # Stopping now interrupts the slow hook: it records no_confirmation too,
    # and FINAL_WRITE persists both failures.
    from custom_components.restart_hooks import _async_shutdown_job

    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    hass.bus.async_fire("homeassistant_final_write")
    await hass.async_block_till_done()
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert len(stored.outstanding) == 2
    assert {item["status"] for item in stored.outstanding.values()} == {
        "no_confirmation"
    }


async def test_prunes_failures_for_removed_hooks(
    hass: HomeAssistant,
) -> None:
    """D16: failures for unconfigured or deleted hooks are dropped at startup."""
    registry_id = await _setup_fail_script(hass)
    marker = _clean_marker(
        outstanding={
            f"pre:{registry_id}": {
                "script": "script.probe_fail",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            "pre:deadbeefdeadbeefdeadbeefdeadbeef": {
                "script": "script.deleted",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            "post:script.ghost": {
                "script": "script.ghost",
                "status": "error",
                "error": "script not found",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    # probe_fail is no longer configured: everything must be pruned.
    entry = await _setup_entry(hass, marker=marker)
    await hass.async_block_till_done()
    # The prune happens in the startup background task: await it directly.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert entry.runtime_data.outstanding == {}
    assert ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}")) is None
    # And a configured hook keeps its failure.
    entry2_options = {CONF_PRE_SCRIPTS: ["script.probe_fail"]}
    hass.config_entries.async_update_entry(entry, options=entry2_options)
    marker2 = _clean_marker(
        outstanding={
            f"pre:{registry_id}": {
                "script": "script.probe_fail",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    await RestartHooksStore(hass).async_save(marker2)
    # A fresh HA session: clear the entry session record and the
    # hass-level lifecycle owner (the shutdown flag must not leak
    # across the simulated restart).
    hass.data.pop(DOMAIN)
    hass.data.pop(_OWNER_KEY)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The re-raise happens in the startup background task, which
    # block_till_done alone does not wait out: await it directly.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {f"pre:{registry_id}"}
    assert (
        ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}")) is not None
    )


async def test_renamed_successful_post_clears_stable_issue(
    hass: HomeAssistant,
) -> None:
    """B6: a renamed hook clears its issue, which uses the stable registry id."""
    await _setup_post_script(hass)
    registry = er.async_get(hass)
    probe_entry = registry.async_get("script.probe_post")
    assert probe_entry is not None
    registry_id = probe_entry.id
    marker = _clean_marker(
        outstanding={
            f"post:{registry_id}": {
                "script": "script.probe_post",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_POST_SCRIPTS: ["script.probe_post"]},
        marker=marker,
    )
    await hass.async_block_till_done()
    # The seeded failure was re-raised under the stable id, then the
    # succeeding run cleared it again. Both happen in the startup
    # background task: await it directly.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == set()
    from custom_components.restart_hooks import _async_shutdown_job

    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    hass.bus.async_fire("homeassistant_final_write")
    await hass.async_block_till_done()
    # A legacy entity-id-based issue left by an older version.
    ir.async_create_issue(
        hass,
        DOMAIN,
        "post_probe_post",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="post_hook_failed",
        translation_placeholders={
            "script": "script.probe_post",
            "error": "timeout",
            "when": "then",
        },
    )
    # Rename the script after configuration: the stored registry id still
    # resolves, the hook succeeds, and no issue is left behind.
    registry.async_update_entity(
        "script.probe_post", new_entity_id="script.probe_renamed"
    )
    await hass.async_block_till_done()
    # The startup post must have run (and cleared the seeded failure)
    # before the simulated restart below: await the background task.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    # A fresh HA session: clear the entry session record and the
    # hass-level lifecycle owner (the shutdown flag must not leak
    # across the simulated restart).
    hass.data.pop(DOMAIN)
    hass.data.pop(_OWNER_KEY)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The post dispatch runs in the startup background task, which
    # block_till_done alone does not wait out: await it directly.
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert entry.runtime_data.post_results == [
        {"script": "script.probe_renamed", "status": "ok"}
    ]
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


async def test_reload_during_startup_reschedules_unfinished_work(
    hass: HomeAssistant,
) -> None:
    """B4: a reload that interrupts startup reschedules only unfinished hooks."""
    POST_EVENTS.clear()

    @callback
    def _record(event: Event) -> None:
        POST_EVENTS.append(dict(event.data))

    hass.bus.async_listen("post_ran", _record)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_post": {
                    "sequence": [
                        {
                            "event": "post_ran",
                            "event_data": {
                                "reason": "{{ reason }}",
                                "clean": "{{ clean }}",
                                "previous_version": "{{ previous_version }}",
                            },
                        },
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
                "probe_pause": {
                    "sequence": [
                        {"delay": {"seconds": 5}},
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    entry = await _setup_entry(
        hass,
        options={
            CONF_POST_SCRIPTS: ["script.probe_post", "script.probe_pause"]
        },
    )
    # Wait until probe_post finished; probe_pause is then in its long delay.
    start = time.monotonic()
    while len(entry.runtime_data.post_results) < 1:
        assert time.monotonic() - start < 5, "post hooks never started"
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # probe_post completed before the reload and is not re-run; probe_pause
    # was interrupted (recorded no_confirmation) and is not re-run either.
    assert POST_EVENTS == [
        {"reason": "first_start", "clean": None, "previous_version": None}
    ]
    assert [result["script"] for result in entry.runtime_data.post_results] == [
        "script.probe_post",
        "script.probe_pause",
    ]
    assert [result["status"] for result in entry.runtime_data.post_results] == [
        "ok",
        "no_confirmation",
    ]


async def test_v1_marker_migrates_to_v2(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A v1 marker (no at/version/boot/post/outstanding) loads and migrates."""
    hass_storage["restart_hooks"] = {
        "version": 1,
        "minor_version": 1,
        "key": "restart_hooks",
        "data": {
            "phase": "clean",
            "pre_results": [{"script": "script.old", "status": "ok"}],
        },
    }
    entry = await _setup_entry(hass)
    assert entry.runtime_data.pre_results == [
        {"script": "script.old", "status": "ok"}
    ]
    assert entry.runtime_data.outstanding == {}
    # No version and no boot time: a clean non-update restart.
    assert entry.runtime_data.reason == "restart_or_reboot"
    stored = hass_storage["restart_hooks"]
    assert stored["version"] == 2
    assert stored["data"]["outstanding"] == {}
    assert stored["data"]["post_results"] == []


async def test_setup_migrates_entity_ids_to_registry_ids(
    hass: HomeAssistant,
) -> None:
    """D15: options written as entity ids are migrated to registry ids."""
    await _setup_post_script(hass)
    entry = await _setup_entry(
        hass, options={CONF_POST_SCRIPTS: ["script.probe_post"]}
    )
    registry = er.async_get(hass)
    registry_entry = registry.async_get("script.probe_post")
    assert registry_entry is not None
    assert entry.options[CONF_POST_SCRIPTS] == [registry_entry.id]


async def test_reload_before_started_keeps_session(hass: HomeAssistant) -> None:
    """A reload while still starting reuses the session, not the Store."""
    hass.set_state(CoreState.starting)
    await _setup_post_script(hass)
    entry = await _setup_entry(
        hass, options={CONF_POST_SCRIPTS: ["script.probe_post"]}
    )
    assert entry.runtime_data.reason == "first_start"
    started_count = hass.bus.async_listeners().get("homeassistant_started", 0)
    assert started_count >= 1
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.reason == "first_start"
    assert entry.runtime_data.clean is None
    assert ir.async_get(hass).issues.get((DOMAIN, "unclean_shutdown")) is None
    # Exactly one STARTED listener: the old one left with the old entry.
    assert hass.bus.async_listeners().get("homeassistant_started", 0) == (
        started_count
    )
    await hass.async_start()
    await _await_startup_task(hass, entry)
    assert len(POST_EVENTS) == 1
    assert entry.runtime_data.post_results == [
        {"script": "script.probe_post", "status": "ok"}
    ]


async def test_remove_entry_clears_store_and_issues(
    hass: HomeAssistant,
) -> None:
    """Removing the entry drops the marker and issues; re-add is first_start."""
    registry_id = await _setup_fail_script(hass)
    marker = _clean_marker(
        pre_results=[
            {
                "script": "script.probe_fail",
                "status": "timeout",
                "error": "timeout",
            }
        ],
        outstanding={
            "pre:script.probe_fail": {
                "script": "script.probe_fail",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            }
        },
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: ["script.probe_fail"]},
        marker=marker,
    )
    await _await_startup_task(hass, entry)
    assert ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}")) is not None
    assert await RestartHooksStore(hass).async_load() is not None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await RestartHooksStore(hass).async_load() is None
    assert not [
        key for key in ir.async_get(hass).issues if key[0] == DOMAIN
    ]
    # Re-add after a simulated restart (fresh session, same disk store).
    entry2 = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry2.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry2.entry_id)
    await _await_startup_task(hass, entry2)
    assert entry2.runtime_data.reason == "first_start"
    assert entry2.runtime_data.clean is None
    assert ir.async_get(hass).issues.get((DOMAIN, "unclean_shutdown")) is None


async def test_reload_runs_nothing_new(hass: HomeAssistant) -> None:
    """A reload keeps the reason and does not re-run post hooks or issues."""
    await _setup_post_script(hass)
    started_events: list[dict[str, Any]] = []

    @callback
    def _record_started(event: Event) -> None:
        started_events.append(dict(event.data))

    hass.bus.async_listen(EVENT_RESTART_HOOKS_STARTED, _record_started)
    with patch(
        "custom_components.restart_hooks._async_boot_timestamp",
        return_value="boot-1",
    ):
        entry = await _setup_entry(
            hass,
            options={CONF_POST_SCRIPTS: ["script.probe_post"]},
            marker=_clean_marker(),
        )
        await _await_startup_task(hass, entry)
    assert entry.runtime_data.reason == "restart"
    assert len(POST_EVENTS) == 1
    assert len(started_events) == 1
    POST_EVENTS.clear()
    started_events.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.reason == "restart"
    assert entry.runtime_data.clean is True
    assert POST_EVENTS == []
    assert started_events == []
    assert ir.async_get(hass).issues.get((DOMAIN, "post_probe_post")) is None


async def test_deleted_script_with_registry_entry_keeps_without_proof(
    hass: HomeAssistant,
) -> None:
    """F2/d: a YAML-deleted script with an empty key set is kept, not pruned.

    The key is removed from the raw config and scripts reloaded, so the
    read is clean but EMPTY — and an empty key set no longer proves
    deletion (it is indistinguishable from a misplaced section or an
    unloaded domain). The seeded failures are kept and re-raised, and the
    post hook records an error. Deletion still prunes through the
    registry (entry gone), disablement, or unconfiguration.
    """
    files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": (
            "gone:\n"
            "  sequence:\n"
            "    - variables:\n"
            "        hook_result:\n"
            "          ok: true\n"
            "    - stop: done\n"
            "      response_variable: hook_result\n"
        ),
    }
    with patch_yaml_files(files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ref = registry.async_get("script.gone").id
    deleted_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": "{}\n",
    }
    with patch_yaml_files(deleted_files):
        await hass.services.async_call("script", "reload", {}, blocking=True)
        await hass.async_block_till_done()
        # The registry keeps a restored placeholder entry, but the entity
        # and its service are gone — and the raw config no longer has key.
        leftover = hass.states.get("script.gone")
        assert leftover is not None
        assert leftover.state == "unavailable"
        assert leftover.attributes.get("restored")
        assert not hass.services.has_service("script", "gone")
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await _await_startup_task(hass, entry)
        assert classify_hook_ref(
            hass, ref, await _async_script_config_keys(hass)
        ) == "ok"
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_renamed_then_replaced_script_pruned_as_deleted(
    hass: HomeAssistant,
) -> None:
    """P2: a rename whose key is then replaced is a deletion, not a gap.

    script.old_cleanup is renamed to script.shutdown_cleanup, then the YAML
    key is replaced by shutdown_cleanup and scripts reloaded. The old entry
    keeps the entity id as a restored placeholder while the replacement
    owns the script.shutdown_cleanup service (as script.shutdown_cleanup_2).
    The raw config loads cleanly without the old key — positive proof the
    old hook is deleted: seeded failures are pruned, issues dropped, the
    hook is skipped, and the replacement never runs in its place.
    """
    old_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": (
            "old_cleanup:\n"
            "  sequence:\n"
            "    - variables:\n"
            "        hook_result:\n"
            "          ok: true\n"
            "    - stop: done\n"
            "      response_variable: hook_result\n"
        ),
    }
    new_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": (
            "shutdown_cleanup:\n"
            "  sequence:\n"
            "    - variables:\n"
            "        hook_result:\n"
            "          ok: true\n"
            "    - stop: done\n"
            "      response_variable: hook_result\n"
        ),
    }
    with patch_yaml_files(old_files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ref = registry.async_get("script.old_cleanup").id
    registry.async_update_entity(
        "script.old_cleanup", new_entity_id="script.shutdown_cleanup"
    )
    await hass.async_block_till_done()
    with patch_yaml_files(new_files):
        await hass.services.async_call("script", "reload", {}, blocking=True)
        await hass.async_block_till_done()
        # Collision shape: the old entry keeps the name as a restored
        # placeholder; the replacement owns the service under a suffixed
        # name — and the raw config no longer has the old key.
        old_entry = registry.async_get("script.shutdown_cleanup")
        assert old_entry is not None and old_entry.id == ref
        assert old_entry.unique_id == "old_cleanup"
        new_entry = registry.async_get("script.shutdown_cleanup_2")
        assert new_entry is not None
        assert new_entry.unique_id == "shutdown_cleanup"
        assert not hass.services.has_service("script", "old_cleanup")
        assert hass.services.has_service("script", "shutdown_cleanup")
        stub = hass.states.get("script.shutdown_cleanup")
        assert stub is not None
        assert stub.state == "unavailable"
        assert stub.attributes.get("restored")
        keys = await _async_script_config_keys(hass)
        assert keys == {"shutdown_cleanup"}
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.old_cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.old_cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await _await_startup_task(hass, entry)
        assert classify_hook_ref(hass, ref, keys) == "deleted"
        assert entry.runtime_data.outstanding == {}
        assert entry.runtime_data.post_results == []
        assert not [
            key for key in ir.async_get(hass).issues if key[0] == DOMAIN
        ]


async def test_invalid_script_body_keeps_failure_at_cold_start(
    hass: HomeAssistant,
) -> None:
    """a: an invalid script body at cold start keeps failures and errors.

    The key is present in the raw config but its body is a list, not a
    mapping, so the read is uncertain (None) and the script has no
    service. That is not a deletion: the seeded failures are kept and
    re-raised, and the post hook is recorded as an error, not skipped
    silently.
    """
    hass.set_state(CoreState.starting)
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": "cleanup:\n  - event: cleanup_run\n",
    }
    with patch_yaml_files(files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
        await hass.async_block_till_done()
        assert not hass.services.has_service("script", "cleanup")
        keys = await _async_script_config_keys(hass)
        assert keys is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await hass.async_block_till_done()
        data = entry.runtime_data
        if data.startup_task is not None:
            await asyncio.wait_for(data.startup_task, 30)
        await hass.async_block_till_done()
        stub = hass.states.get("script.cleanup")
        assert stub is not None
        assert stub.state == "unavailable"
        assert stub.attributes.get("restored")
        assert classify_hook_ref(hass, ref, keys) == "ok"
        assert set(entry.runtime_data.outstanding) == {f"pre:{ref}", f"post:{ref}"}
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"


async def test_invalid_body_reload_keeps_pre_failure_at_shutdown(
    hass: HomeAssistant,
) -> None:
    """b: an invalid body introduced by reload keeps the pre failure.

    The script is valid at startup (failure kept, issue raised), then a
    reload with an invalid body drops its service. The next shutdown must
    keep the pre failure: no config read, no pruning — the dispatch attempt
    records an error and the failure stays.
    """
    from custom_components.restart_hooks import _async_shutdown_job

    valid_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": (
            "cleanup:\n"
            "  sequence:\n"
            "    - variables:\n"
            "        hook_result:\n"
            "          ok: true\n"
            "    - stop: done\n"
            "      response_variable: hook_result\n"
        ),
    }
    invalid_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": "cleanup:\n  - event: cleanup_run\n",
    }
    with patch_yaml_files(valid_files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ref = registry.async_get("script.cleanup").id
    assert hass.services.has_service("script", "cleanup")
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass, options={CONF_PRE_SCRIPTS: [ref]}, marker=marker
    )
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {f"pre:{ref}"}
    with patch_yaml_files(invalid_files):
        await hass.services.async_call("script", "reload", {}, blocking=True)
    await hass.async_block_till_done()
    assert not hass.services.has_service("script", "cleanup")
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {f"pre:{ref}"}
    assert len(entry.runtime_data.pre_results) == 1
    assert entry.runtime_data.pre_results[0]["status"] == "error"


async def test_renamed_collision_with_invalid_body_keeps_failure(
    hass: HomeAssistant,
) -> None:
    """c: rename-then-replace where the replacement body is invalid.

    The replacement key is present but its body is a list, not a mapping,
    so the whole read is uncertain (None) — even the old hook's absence
    proves nothing while the config is broken. Both hooks' seeded failures
    are kept and re-raised, and both post runs record errors.
    """
    old_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": (
            "old_cleanup:\n"
            "  sequence:\n"
            "    - variables:\n"
            "        hook_result:\n"
            "          ok: true\n"
            "    - stop: done\n"
            "      response_variable: hook_result\n"
        ),
    }
    new_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": (
            "shutdown_cleanup:\n"
            "  sequence:\n"
            "    - variables:\n"
            "        hook_result:\n"
            "          ok: true\n"
            "    - stop: done\n"
            "      response_variable: hook_result\n"
        ),
    }
    invalid_new_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": "shutdown_cleanup:\n  - event: cleanup_run\n",
    }
    with patch_yaml_files(old_files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    old_ref = registry.async_get("script.old_cleanup").id
    registry.async_update_entity(
        "script.old_cleanup", new_entity_id="script.shutdown_cleanup"
    )
    await hass.async_block_till_done()
    with patch_yaml_files(new_files):
        await hass.services.async_call("script", "reload", {}, blocking=True)
        await hass.async_block_till_done()
        assert registry.async_get("script.shutdown_cleanup_2") is not None
        assert hass.services.has_service("script", "shutdown_cleanup")
    await hass.async_block_till_done()
    new_ref = registry.async_get("script.shutdown_cleanup_2").id
    with patch_yaml_files(invalid_new_files):
        await hass.services.async_call("script", "reload", {}, blocking=True)
        await hass.async_block_till_done()
        assert not hass.services.has_service("script", "old_cleanup")
        assert not hass.services.has_service("script", "shutdown_cleanup")
        keys = await _async_script_config_keys(hass)
        assert keys is None
        assert classify_hook_ref(hass, old_ref, keys) == "ok"
        assert classify_hook_ref(hass, new_ref, keys) == "ok"
        marker = _clean_marker(
            outstanding={
                f"pre:{old_ref}": {
                    "script": "script.old_cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{old_ref}": {
                    "script": "script.old_cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"pre:{new_ref}": {
                    "script": "script.shutdown_cleanup_2",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{new_ref}": {
                    "script": "script.shutdown_cleanup_2",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={
                CONF_PRE_SCRIPTS: [old_ref, new_ref],
                CONF_POST_SCRIPTS: [old_ref, new_ref],
            },
            marker=marker,
        )
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{old_ref}",
            f"post:{old_ref}",
            f"pre:{new_ref}",
            f"post:{new_ref}",
        }
        assert len(entry.runtime_data.post_results) == 2
        assert {item["status"] for item in entry.runtime_data.post_results} == {
            "error"
        }
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 4


async def test_unreadable_config_keeps_failure(
    hass: HomeAssistant,
) -> None:
    """e: a loader failure means uncertain, never deleted.

    The raw config cannot be parsed, so no key set is available. The
    seeded failures are kept by the prune pass and the dispatch gate still
    returns ok (attempt and record, never prune on uncertainty).
    """
    from custom_components.restart_hooks.runner import check_hook_dispatch

    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    broken_files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": "cleanup: [\n",
    }
    with patch_yaml_files(broken_files):
        assert await _async_script_config_keys(hass) is None
        outstanding = {
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
        entry = await _setup_entry(hass, options={CONF_PRE_SCRIPTS: [ref]})
        assert prune_outstanding(
            hass, outstanding, [ref], [], await _async_script_config_keys(hass)
        ) == outstanding
        assert await check_hook_dispatch(hass, entry.entry_id, ref, None) == "ok"


async def test_shutdown_performs_no_config_read(
    hass: HomeAssistant,
) -> None:
    """f: the shutdown pre-hook job never reads the raw config.

    With an invalid script body (service missing, placeholder present) the
    shutdown dispatch attempts the call, records an error, and keeps the
    pre failure — while the config loader stays untouched.
    """
    from custom_components.restart_hooks import _async_shutdown_job
    from custom_components.restart_hooks import runner as runner_module

    hass.set_state(CoreState.starting)
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {
        "configuration.yaml": "script: !include scripts.yaml\n",
        "scripts.yaml": "cleanup:\n  - event: cleanup_run\n",
    }
    with patch_yaml_files(files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
        await hass.async_block_till_done()
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass, options={CONF_PRE_SCRIPTS: [ref]}, marker=marker
        )
        await hass.async_start()
        await hass.async_block_till_done()
        data = entry.runtime_data
        if data.startup_task is not None:
            await asyncio.wait_for(data.startup_task, 30)
        await hass.async_block_till_done()
        assert set(entry.runtime_data.outstanding) == {f"pre:{ref}"}
        calls: list[str] = []
        _real_keys = runner_module._async_script_config_keys

        async def _spy(hass_: HomeAssistant) -> set[str] | None:
            calls.append("keys")
            return await _real_keys(hass_)

        with patch.object(runner_module, "_async_script_config_keys", _spy):
            await _async_shutdown_job(hass, entry)
            await hass.async_block_till_done()
        assert calls == []
        assert set(entry.runtime_data.outstanding) == {f"pre:{ref}"}
        assert len(entry.runtime_data.pre_results) == 1
        assert entry.runtime_data.pre_results[0]["status"] == "error"


async def test_labeled_section_broken_body_keeps_failure(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """g: a broken script in a labeled section keeps the failure.

    ``script hooks:`` (dict include) and ``script more:`` (dir-list
    include) sections name scripts, but their bodies are lists, not
    mappings, so the read is uncertain (None) and the services are
    missing. The seeded failures are kept and each post hook records an
    error.
    """
    hass.set_state(CoreState.starting)
    hass.config.config_dir = str(tmp_path)
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": (
                "script: !include scripts.yaml\n"
                "script hooks: !include hooks.yaml\n"
                "script more: !include_dir_list extras\n"
            ),
            "scripts.yaml": "{}\n",
            "hooks.yaml": "cleanup:\n  - event: cleanup_run\n",
            "extras/b.yaml": "other:\n  - event: other_run\n",
        },
    )
    registry = er.async_get(hass)
    ref = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    ).id
    other_ref = registry.async_get_or_create(
        "script", "script", "other", suggested_object_id="other"
    ).id
    conf = await async_hass_config_yaml(hass)
    assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    assert not hass.services.has_service("script", "cleanup")
    assert not hass.services.has_service("script", "other")
    keys = await _async_script_config_keys(hass)
    assert keys is None
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"pre:{other_ref}": {
                "script": "script.other",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{other_ref}": {
                "script": "script.other",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={
            CONF_PRE_SCRIPTS: [ref, other_ref],
            CONF_POST_SCRIPTS: [ref, other_ref],
        },
        marker=marker,
    )
    await hass.async_start()
    await hass.async_block_till_done()
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {
        f"pre:{ref}",
        f"post:{ref}",
        f"pre:{other_ref}",
        f"post:{other_ref}",
    }
    assert len(
        [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    ) == 4
    assert len(entry.runtime_data.post_results) == 2
    assert all(
        result["status"] == "error"
        for result in entry.runtime_data.post_results
    )


async def test_invalid_sibling_package_keeps_failure(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """h: an invalid sibling package keeps the valid hook's failure.

    The unrelated package is not a mapping, so the whole packages section
    is dropped and the valid packaged hook never loads. That merge error
    makes the read uncertain — the seeded failures are kept, not pruned.
    """
    hass.set_state(CoreState.starting)
    hass.config.config_dir = str(tmp_path)
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": (
                "script: !include scripts.yaml\n"
                "homeassistant:\n"
                "  packages: !include_dir_named packages\n"
            ),
            "scripts.yaml": "{}\n",
            "packages/hooks.yaml": (
                "script:\n"
                "  cleanup:\n"
                "    sequence: []\n"
            ),
            "packages/unrelated.yaml": "false\n",
        },
    )
    registry = er.async_get(hass)
    ref = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    ).id
    conf = await async_hass_config_yaml(hass)
    assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    assert not hass.services.has_service("script", "cleanup")
    assert await _async_script_config_keys(hass) is None
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await hass.async_start()
    await hass.async_block_till_done()
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {f"pre:{ref}", f"post:{ref}"}
    assert len(
        [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    ) == 2
    assert len(entry.runtime_data.post_results) == 1
    assert entry.runtime_data.post_results[0]["status"] == "error"


async def test_packaged_empty_body_keeps_failure(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """i: a packaged ``cleanup: {}`` keeps the failure.

    An empty body never registers a service, but the key is present in the
    raw package — merging must not make it vanish. The seeded failures are
    kept and the post hook records an error.
    """
    hass.set_state(CoreState.starting)
    hass.config.config_dir = str(tmp_path)
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": (
                "script: !include scripts.yaml\n"
                "homeassistant:\n"
                "  packages: !include_dir_named packages\n"
            ),
            "scripts.yaml": "{}\n",
            "packages/hooks.yaml": "script:\n  cleanup: {}\n",
        },
    )
    registry = er.async_get(hass)
    ref = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    ).id
    conf = await async_hass_config_yaml(hass)
    assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    assert not hass.services.has_service("script", "cleanup")
    assert await _async_script_config_keys(hass) == {"cleanup"}
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await hass.async_start()
    await hass.async_block_till_done()
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {f"pre:{ref}", f"post:{ref}"}
    assert len(
        [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    ) == 2
    assert len(entry.runtime_data.post_results) == 1
    assert entry.runtime_data.post_results[0]["status"] == "error"


async def test_genuine_deletion_from_section_and_package_kept(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """j: emptied sections yield an empty key set, so nothing prunes.

    Both keys are removed from a cleanly loading config (labeled section
    emptied, package section emptied) and scripts reloaded — but the read
    is clean and EMPTY, which no longer proves deletion. Both seeded
    failures are kept and re-raised, and both post hooks record errors.
    """
    hass.set_state(CoreState.starting)
    hass.config.config_dir = str(tmp_path)
    valid_body = (
        "  sequence:\n"
        "    - variables:\n"
        "        hook_result:\n"
        "          ok: true\n"
        "    - stop: done\n"
        "      response_variable: hook_result\n"
    )
    packaged_body = "".join(
        f"  {line}\n" if line.strip() else "\n"
        for line in f"packaged:\n{valid_body}".splitlines()
    )
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": (
                "script: !include scripts.yaml\n"
                "script hooks: !include hooks.yaml\n"
                "homeassistant:\n"
                "  packages: !include_dir_named packages\n"
            ),
            "scripts.yaml": "{}\n",
            "hooks.yaml": f"labeled:\n{valid_body}",
            "packages/p.yaml": f"script:\n{packaged_body}",
        },
    )
    registry = er.async_get(hass)
    conf = await async_hass_config_yaml(hass)
    assert await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    assert hass.services.has_service("script", "labeled")
    assert hass.services.has_service("script", "packaged")
    labeled_ref = registry.async_get("script.labeled").id
    packaged_ref = registry.async_get("script.packaged").id
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": (
                "script: !include scripts.yaml\n"
                "script hooks: !include hooks.yaml\n"
                "homeassistant:\n"
                "  packages: !include_dir_named packages\n"
            ),
            "scripts.yaml": "{}\n",
            "hooks.yaml": "{}\n",
            "packages/p.yaml": "{}\n",
        },
    )
    await hass.services.async_call("script", "reload", {}, blocking=True)
    await hass.async_block_till_done()
    assert not hass.services.has_service("script", "labeled")
    assert not hass.services.has_service("script", "packaged")
    assert await _async_script_config_keys(hass) is None
    marker = _clean_marker(
        outstanding={
            f"pre:{labeled_ref}": {
                "script": "script.labeled",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{labeled_ref}": {
                "script": "script.labeled",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"pre:{packaged_ref}": {
                "script": "script.packaged",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{packaged_ref}": {
                "script": "script.packaged",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={
            CONF_PRE_SCRIPTS: [labeled_ref, packaged_ref],
            CONF_POST_SCRIPTS: [labeled_ref, packaged_ref],
        },
        marker=marker,
    )
    await hass.async_start()
    await hass.async_block_till_done()
    data = entry.runtime_data
    if data.startup_task is not None:
        await asyncio.wait_for(data.startup_task, 30)
    await hass.async_block_till_done()
    assert set(entry.runtime_data.outstanding) == {
        f"pre:{labeled_ref}",
        f"post:{labeled_ref}",
        f"pre:{packaged_ref}",
        f"post:{packaged_ref}",
    }
    assert len(entry.runtime_data.post_results) == 2
    assert {item["status"] for item in entry.runtime_data.post_results} == {
        "error"
    }
    assert len(
        [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    ) == 4


@pytest.mark.parametrize("packages_value", ["null", "false", "[]"])
async def test_invalid_packages_shape_keeps_failures(
    hass: HomeAssistant, packages_value: str
) -> None:
    """k: a present-but-invalid packages value means uncertain, keep all.

    ``packages:`` set to null, false or [] is invalid — HA logs "Invalid
    package configuration" and continues — so no key set can prove a
    deletion. The seeded failures are kept and re-raised, and the post
    hook records an error instead of being skipped.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {
        "configuration.yaml": f"homeassistant:\n  packages: {packages_value}\n",
    }
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


@pytest.mark.parametrize(
    "config_body",
    [
        "homeassistant:\n  packages: {}\n",
        "script: {}\n",
    ],
)
async def test_valid_empty_packages_keeps_without_proof(
    hass: HomeAssistant, config_body: str
) -> None:
    """l: an empty key set keeps, even when the config is valid.

    ``packages: {}`` and a config with no ``packages`` key both mean "no
    packages", but the read is EMPTY — and an empty key set no longer
    proves deletion. The seeded failures are kept and re-raised, and the
    post hook records an error.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "gone", suggested_object_id="gone"
    )
    ref = created.id
    files = {"configuration.yaml": config_body}
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


@pytest.mark.parametrize("script_value", ["bogus", "42"])
async def test_invalid_script_section_keeps_failures(
    hass: HomeAssistant, script_value: str
) -> None:
    """m: a present-but-invalid script section means uncertain, keep all.

    A ``script:`` section that is not a mapping, list or null (a scalar,
    a number, ...) is invalid, so no key set can prove a deletion. The
    seeded failures are kept and re-raised, and the post hook records an
    error instead of being skipped. (Falsy top-level values never reach
    the classifier: HA's own loader coerces them to {} first.)
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {"configuration.yaml": f"script: {script_value}\n"}
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_null_script_section_keeps_without_proof(
    hass: HomeAssistant,
) -> None:
    """n: a null script section yields an empty key set, so nothing prunes.

    ``script:`` with nothing under it (e.g. an empty ``!include`` file)
    is valid-empty, but the read is EMPTY — and an empty key set no
    longer proves deletion. The seeded failures are kept and the post
    hook records an error.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "gone", suggested_object_id="gone"
    )
    ref = created.id
    files = {"configuration.yaml": "script:\n"}
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_mixed_merge_list_keeps_failures(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """o: a mixed !include_dir_merge_list keeps failures after setup fails.

    One sibling script is valid, one entry is a bare `- cleanup` scalar.
    HA fails script validation for the whole domain on the scalar item, so
    the service is missing — and the key set must be uncertain (None), not
    a clean set missing the key. Both seeded failures are kept and
    re-raised, and the post hook records an error instead of pruning.
    """
    hass.set_state(CoreState.starting)
    hass.config.config_dir = str(tmp_path)
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": "script: !include_dir_merge_list scripts\n",
            "scripts/valid.yaml": "- ok_hook:\n    sequence: []\n",
            "scripts/bad.yaml": "- cleanup\n",
        },
    )
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    conf = await async_hass_config_yaml(hass)
    assert not await async_setup_component(hass, "script", conf)
    await hass.async_block_till_done()
    assert not hass.services.has_service("script", "cleanup")
    assert await _async_script_config_keys(hass) is None
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await hass.async_start()
    await _await_startup_task(hass, entry)
    assert set(entry.runtime_data.outstanding) == {
        f"pre:{ref}",
        f"post:{ref}",
    }
    assert len(entry.runtime_data.post_results) == 1
    assert entry.runtime_data.post_results[0]["status"] == "error"
    assert len(
        [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    ) == 2


@pytest.mark.parametrize("bad_item", ["cleanup", "null", "[cleanup]", "42"])
async def test_merge_list_item_shapes_keep_failures(
    hass: HomeAssistant, bad_item: str
) -> None:
    """p: any unreadable list item (scalar, null, nested list, int) keeps.

    Each shape kills HA's script validation for the whole section, so the
    key set is uncertain and both seeded failures are kept and re-raised
    instead of pruned.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {
        "configuration.yaml": (
            "script:\n  - ok_hook:\n      sequence: []\n  - " + bad_item + "\n"
        ),
    }
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_mixed_dict_list_null_body_keeps_failures(
    hass: HomeAssistant,
) -> None:
    """q: Codex's repro — a null body in a mixed list keeps everything.

    ``script: [{other: {...}}, {unfinished: null}]`` fails HA's validation
    for the whole domain, so no service exists. The null body makes the
    read uncertain (None): both seeded failures are kept and re-raised,
    and the post hook records an error instead of pruning.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {
        "configuration.yaml": (
            "script:\n"
            "  - other:\n"
            "      sequence: []\n"
            "  - unfinished:\n"
        ),
    }
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


@pytest.mark.parametrize("body", ["null", "42", "text", "[]", "true"])
async def test_dict_section_body_shapes_keep_failures(
    hass: HomeAssistant, body: str
) -> None:
    """r: any non-mapping body in a dict section (null, number, string,
    list, boolean) makes the read uncertain, so the seeded failures are
    kept and re-raised instead of pruned.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "gone", suggested_object_id="gone"
    )
    ref = created.id
    files = {"configuration.yaml": f"script:\n  cleanup: {body}\n"}
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_dead_domain_returns_no_keys(hass: HomeAssistant) -> None:
    """s: with the script domain failed or not loaded there is no key set.

    The config names a script but the domain was never set up, so the
    classifier gets None: pruning does not happen and the hook is not
    classified as deleted.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {
        "configuration.yaml": "script:\n  other:\n    sequence: []\n",
    }
    with patch_yaml_files(files):
        assert "script" not in hass.config.components
        assert await _async_script_config_keys(hass) is None
        outstanding = {
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
        assert prune_outstanding(
            hass, outstanding, [ref], [], await _async_script_config_keys(hass)
        ) == outstanding
        assert classify_hook_ref(hass, ref, None) == "ok"


async def test_healthy_domain_genuine_deletion_prunes(
    hass: HomeAssistant,
) -> None:
    """guard: a healthy domain with a genuine deletion still prunes.

    The script domain sets up successfully and the raw config loads
    cleanly without the hook's key — positive proof the script is gone —
    so the seeded failures are dropped, no issue is raised and the hook
    is skipped. (Evolved from the round-11 all-dict-list guard: the
    domain setup is what makes this the healthy case G1 allows through.)
    """
    files = {
        "configuration.yaml": (
            "script:\n"
            "  - ok_hook:\n"
            "      sequence:\n"
            "        - variables:\n"
            "            hook_result:\n"
            "              ok: true\n"
            "        - stop: done\n"
            "          response_variable: hook_result\n"
        ),
    }
    with patch_yaml_files(files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
        await hass.async_block_till_done()
        assert "script" in hass.config.components
        assert hass.services.has_service("script", "ok_hook")
        registry = er.async_get(hass)
        created = registry.async_get_or_create(
            "script", "script", "gone", suggested_object_id="gone"
        )
        ref = created.id
        assert await _async_script_config_keys(hass) == {"ok_hook"}
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.gone",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert entry.runtime_data.outstanding == {}
        assert entry.runtime_data.post_results == []
        assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


@pytest.mark.parametrize("with_package", [False, True])
async def test_misplaced_script_include_keeps_failures(
    hass: HomeAssistant, tmp_path: Path, with_package: bool
) -> None:
    """t: B1 — script include indented under homeassistant: keeps everything.

    The misplaced block fails HA's full-startup validation, but
    script.reload validates only the script domain: with a package
    defining ``other`` the reload succeeds and the domain stays up, while
    the read must still be uncertain. Both variants keep the seeded
    failures and re-raise their issues.
    """
    hass.set_state(CoreState.starting)
    hass.config.config_dir = str(tmp_path)
    top = "homeassistant:\n  script: !include scripts.yaml\n"
    if with_package:
        top += (
            "  packages:\n"
            "    extra:\n"
            "      script:\n"
            "        other:\n"
            "          sequence: []\n"
        )
    await hass.async_add_executor_job(
        _write_files,
        tmp_path,
        {
            "configuration.yaml": top,
            "scripts.yaml": (
                "cleanup:\n"
                "  sequence:\n"
                "    - variables:\n"
                "        hook_result:\n"
                "          ok: true\n"
                "    - stop: done\n"
                "      response_variable: hook_result\n"
            ),
        },
    )
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    if with_package:
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
        await hass.async_block_till_done()
        assert hass.services.has_service("script", "other")
        assert "script" in hass.config.components
        await hass.services.async_call("script", "reload", {}, blocking=True)
        await hass.async_block_till_done()
    assert not hass.services.has_service("script", "cleanup")
    assert await _async_script_config_keys(hass) is None
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.cleanup",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await hass.async_start()
    await _await_startup_task(hass, entry)
    assert set(entry.runtime_data.outstanding) == {
        f"pre:{ref}",
        f"post:{ref}",
    }
    assert len(entry.runtime_data.post_results) == 1
    assert entry.runtime_data.post_results[0]["status"] == "error"
    assert len(
        [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    ) == 2


@pytest.mark.parametrize(
    ("config_yaml", "extra_files"),
    [
        (
            "automation:\n  script: !include scripts.yaml\n",
            {"scripts.yaml": "cleanup:\n  sequence: []\n"},
        ),
        (
            "http:\n  script: !include scripts.yaml\n",
            {"scripts.yaml": "cleanup:\n  sequence: []\n"},
        ),
        (
            "scripts:\n  cleanup:\n    sequence: []\n",
            {},
        ),
    ],
    ids=["under_automation", "under_http", "scripts_typo"],
)
async def test_misplaced_or_typoed_section_keeps_failures(
    hass: HomeAssistant, config_yaml: str, extra_files: dict[str, str]
) -> None:
    """u: B2 — a script block HA skips keeps the failures.

    Under ``automation:`` or ``http:``, or under the ``scripts:`` typo,
    HA never loads the section: the read is empty and the domain stays
    down, so the seeded failures are kept and re-raised instead of
    pruned.
    """
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {"configuration.yaml": config_yaml, **extra_files}
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_empty_domain_keeps_failures(hass: HomeAssistant) -> None:
    """v: an empty but loaded script domain still yields no proof.

    The domain is up with no scripts and the section is a valid empty
    mapping — but an empty key set never proves a deletion, so the
    seeded failures are kept and re-raised.
    """
    assert await async_setup_component(hass, "script", {})
    await hass.async_block_till_done()
    assert "script" in hass.config.components
    registry = er.async_get(hass)
    created = registry.async_get_or_create(
        "script", "script", "cleanup", suggested_object_id="cleanup"
    )
    ref = created.id
    files = {"configuration.yaml": "script: {}\n"}
    with patch_yaml_files(files):
        assert await _async_script_config_keys(hass) is None
        marker = _clean_marker(
            outstanding={
                f"pre:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
                f"post:{ref}": {
                    "script": "script.cleanup",
                    "status": "timeout",
                    "error": "timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                },
            }
        )
        entry = await _setup_entry(
            hass,
            options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
            marker=marker,
        )
        await hass.async_start()
        await _await_startup_task(hass, entry)
        assert set(entry.runtime_data.outstanding) == {
            f"pre:{ref}",
            f"post:{ref}",
        }
        assert len(entry.runtime_data.post_results) == 1
        assert entry.runtime_data.post_results[0]["status"] == "error"
        assert len(
            [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
        ) == 2


async def test_config_read_runs_off_loop(hass: HomeAssistant) -> None:
    """V8: the synchronous config read runs in the executor, not on loop.

    The YAML load, section walk and core-schema validation are one executor
    job; only the package merge stays on the loop (it awaits integration
    loading). The spy asserts the read's sync work went through
    async_add_executor_job.
    """
    from unittest.mock import patch

    from custom_components.restart_hooks.runner import _read_config_blocking

    files = {"configuration.yaml": "script:\n  ok_hook:\n    sequence: []\n"}
    with patch_yaml_files(files):
        conf = await async_hass_config_yaml(hass)
        assert await async_setup_component(hass, "script", conf)
        await hass.async_block_till_done()
        calls: list[str] = []
        orig = hass.async_add_executor_job

        async def spy(func: Any, *args: Any) -> Any:
            calls.append(getattr(func, "__name__", repr(func)))
            return await orig(func, *args)

        with patch.object(hass, "async_add_executor_job", spy):
            assert await _async_script_config_keys(hass) == {"ok_hook"}
        assert _read_config_blocking.__name__ in calls


async def test_deleted_script_registry_removed_pruned_and_skipped(
    hass: HomeAssistant,
) -> None:
    """F2: a script whose registry entry is gone is pruned and never runs.

    The configured ref is a bare registry id that resolves to nothing. The
    old failure is dropped, and the post dispatch skips the hook instead of
    raising a fresh issue for the missing id.
    """
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "gone": {
                    "sequence": [
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                }
            }
        },
    )
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ref = registry.async_get("script.gone").id
    registry.async_remove("script.gone")
    await hass.async_block_till_done()
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.gone",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.gone",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await _await_startup_task(hass, entry)
    assert entry.runtime_data.outstanding == {}
    assert entry.runtime_data.post_results == []
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


async def test_disabled_script_pruned_and_skipped(
    hass: HomeAssistant,
) -> None:
    """D18: a disabled hook script counts as removed: pruned and skipped."""
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "dis": {
                    "sequence": [
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                }
            }
        },
    )
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    ref = registry.async_get("script.dis").id
    registry.async_update_entity(
        "script.dis", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.get("script.dis") is None
    marker = _clean_marker(
        outstanding={
            f"pre:{ref}": {
                "script": "script.dis",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
            f"post:{ref}": {
                "script": "script.dis",
                "status": "timeout",
                "error": "timeout",
                "at": "2026-01-01T00:00:00+00:00",
            },
        }
    )
    entry = await _setup_entry(
        hass,
        options={CONF_PRE_SCRIPTS: [ref], CONF_POST_SCRIPTS: [ref]},
        marker=marker,
    )
    await _await_startup_task(hass, entry)
    assert entry.runtime_data.outstanding == {}
    assert entry.runtime_data.post_results == []
    assert not [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]


async def test_remove_during_pending_save_leaves_no_store_file(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """F4: removing the entry while a progress save is delayed writes nothing.

    The per-hook save is held inside Store loading while the entry is
    removed. Removal cancels and drains the pending save, so the marker is
    gone afterwards — and re-adding the integration reports first_start,
    not a false crash.
    """
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "first": {
                    "sequence": [
                        {"variables": {"hook_result": {"ok": False}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
                "second": {
                    "sequence": [
                        {"delay": {"seconds": 30}},
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    # Defer startup until the load gate is in place: no race between the
    # first progress save and the patch.
    hass.set_state(CoreState.starting)
    entry = await _setup_entry(
        hass, options={CONF_POST_SCRIPTS: ["script.first", "script.second"]}
    )
    store = entry.runtime_data.store
    gate = asyncio.Event()
    release = asyncio.Event()
    orig_load = store.async_load

    async def _gated_load() -> ShutdownMarker | None:
        gate.set()
        await release.wait()
        return await orig_load()

    with patch.object(store, "async_load", _gated_load):
        await hass.async_start()
        # The first post hook fails at once; its progress save blocks in the
        # gated load.
        await asyncio.wait_for(gate.wait(), 10)
        await hass.config_entries.async_remove(entry.entry_id)
        assert DOMAIN not in hass_storage
        release.set()
        await hass.async_block_till_done()
        assert DOMAIN not in hass_storage
    options = {CONF_POST_SCRIPTS: ["script.first", "script.second"]}
    entry2 = await _setup_entry(hass, options=options)
    # No leftover running marker: a fresh session starts clean, not as a
    # false crash.
    assert entry2.runtime_data.reason == "first_start"
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_RUNNING


async def test_v1_marker_failure_seeded_to_outstanding(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A v1 marker's failing pre results become outstanding failures (note).

    v1 stored results but no outstanding map; the migration seeds it so the
    next startup re-raises whatever is still open (and prunes what is gone).
    """
    registry_id = await _setup_fail_script(hass)
    hass_storage["restart_hooks"] = {
        "version": 1,
        "minor_version": 1,
        "key": "restart_hooks",
        "data": {
            "phase": "clean",
            "pre_results": [
                {
                    "script": "script.probe_fail",
                    "status": "timeout",
                    "error": "timeout",
                }
            ],
        },
    }
    entry = await _setup_entry(hass, options={CONF_PRE_SCRIPTS: ["script.probe_fail"]})
    await _await_startup_task(hass, entry)
    assert set(entry.runtime_data.outstanding) == {f"pre:{registry_id}"}
    issue = ir.async_get(hass).issues.get((DOMAIN, f"pre_{registry_id}"))
    assert issue is not None and issue.active
