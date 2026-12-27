"""Integration tests for the Stage 1 shutdown path (D3-D5, V1, D13)."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import (
    EVENT_HOMEASSISTANT_FINAL_WRITE,
    EVENT_HOMEASSISTANT_STARTED,
    CoreState,
    Event,
    HomeAssistant,
    ServiceRegistry,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.restart_hooks import _async_shutdown_job, _timeout_option
from custom_components.restart_hooks.const import (
    CONF_POST_HOOK_TIMEOUT,
    CONF_POST_SCRIPTS,
    CONF_PRE_HOOK_TIMEOUT,
    CONF_PRE_SCRIPTS,
    CONF_PRE_TOTAL_TIMEOUT,
    DEFAULT_POST_HOOK_TIMEOUT,
    DEFAULT_PRE_HOOK_TIMEOUT,
    DEFAULT_PRE_TOTAL_TIMEOUT,
    DOMAIN,
    EVENT_RESTART_HOOKS_STARTED,
    MAX_PRE_HOOK_TIMEOUT,
    MAX_PRE_TOTAL_TIMEOUT,
    PHASE_CLEAN,
    PHASE_RUNNING,
)
from custom_components.restart_hooks.store import RestartHooksStore

# The whole shutdown job (hooks, turn-off, cancel waits) must return by
# the 15 s D13 cap. The tolerance covers only loop scheduling around the
# test's own clock reads, not integration work.
STOP_CAP_SECONDS = 15.0
STOP_SCHEDULING_TOLERANCE = 0.5


CONFIRM_TAIL = [
    {"variables": {"hook_result": {"ok": True}}},
    {"stop": "done", "response_variable": "hook_result"},
]


async def _setup_entry(
    hass: HomeAssistant, options: dict[str, Any]
) -> MockConfigEntry:
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_pre": {
                    "sequence": [
                        {"event": "pre_ran", "event_data": {"n": 1}},
                        {"variables": {"hook_result": {"ok": True}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
                "probe_slow": {
                    "sequence": [
                        {"delay": {"seconds": 30}},
                        {"event": "pre_ran", "event_data": {"n": "slow"}},
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _shutdown_job_names(hass: HomeAssistant) -> list[str]:
    """Return the names of the registered Stage 1 shutdown jobs."""
    return [getattr(job.job, "name", "") for job in hass._shutdown_jobs]


async def test_shutdown_job_registered(hass: HomeAssistant) -> None:
    """Setup registers the Stage 1 shutdown job (not a STOP listener)."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert entry is not None
    assert "restart_hooks_shutdown" in _shutdown_job_names(hass)


async def test_reload_keeps_single_shutdown_job(hass: HomeAssistant) -> None:
    """A reload replaces the shutdown job instead of adding a second one."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert _shutdown_job_names(hass).count("restart_hooks_shutdown") == 1
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _shutdown_job_names(hass).count("restart_hooks_shutdown") == 1


async def test_unload_removes_shutdown_job(hass: HomeAssistant) -> None:
    """Unloading the entry removes its shutdown job."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert "restart_hooks_shutdown" in _shutdown_job_names(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert "restart_hooks_shutdown" not in _shutdown_job_names(hass)


async def test_reload_runs_hooks_once(hass: HomeAssistant) -> None:
    """After a reload the hooks run exactly once, not once per setup."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert events == [{"n": 1}]


def _final_write_count(hass: HomeAssistant) -> int:
    """Return the number of FINAL_WRITE listeners."""
    return hass.bus.async_listeners().get("homeassistant_final_write", 0)


async def test_final_write_listener_kept_on_unload(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Unloading before FINAL_WRITE keeps the pending save listener (S1/P4).

    The listener lives in the hass-level owner, not in per-entry unload
    hooks, so a reload during shutdown cannot lose the clean marker. It
    fires exactly once at FINAL_WRITE and cleans itself up.
    """
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    before = _final_write_count(hass)
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert _final_write_count(hass) == before + 1
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _final_write_count(hass) == before + 1
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    # Our listener fired exactly once: the clean marker is saved and the
    # pending record is cleared with it (core's own one-shot FINAL_WRITE
    # listeners are consumed by the fire too).
    from custom_components.restart_hooks import _owner

    assert not _owner(hass).final_write_pending
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"


async def test_unload_after_final_write_logs_no_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Unloading after FINAL_WRITE fired must not trip the listener remover."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    caplog.clear()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert "Unable to remove unknown job listener" not in caplog.text


def test_timeout_option_clamps_pre_maxima() -> None:
    """Stored pre timeouts above 15 s are clamped; post limits unchanged."""
    assert _timeout_option(
        {CONF_PRE_HOOK_TIMEOUT: 60.0},
        CONF_PRE_HOOK_TIMEOUT,
        DEFAULT_PRE_HOOK_TIMEOUT,
        MAX_PRE_HOOK_TIMEOUT,
    ) == 15.0
    assert _timeout_option(
        {CONF_PRE_TOTAL_TIMEOUT: 30.0},
        CONF_PRE_TOTAL_TIMEOUT,
        DEFAULT_PRE_TOTAL_TIMEOUT,
        MAX_PRE_TOTAL_TIMEOUT,
    ) == 15.0
    assert _timeout_option(
        {CONF_POST_HOOK_TIMEOUT: 600.0},
        CONF_POST_HOOK_TIMEOUT,
        DEFAULT_POST_HOOK_TIMEOUT,
    ) == 600.0
    assert _timeout_option(
        {}, CONF_PRE_HOOK_TIMEOUT, DEFAULT_PRE_HOOK_TIMEOUT, MAX_PRE_HOOK_TIMEOUT
    ) == 10.0
    assert _timeout_option(
        {CONF_PRE_HOOK_TIMEOUT: -5},
        CONF_PRE_HOOK_TIMEOUT,
        DEFAULT_PRE_HOOK_TIMEOUT,
        MAX_PRE_HOOK_TIMEOUT,
    ) == 10.0


async def test_pre_hooks_run_and_clean_marker_saved_at_final_write(
    hass: HomeAssistant,
) -> None:
    """Pre hooks run in Stage 1; the clean marker lands at FINAL_WRITE (D13).

    Stage 1 performs no Store write: between the job and FINAL_WRITE the
    stored marker is still the running one written at setup.
    """
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_pre"],
            CONF_PRE_HOOK_TIMEOUT: 10,
            CONF_PRE_TOTAL_TIMEOUT: 15,
        },
    )
    with patch(
        "custom_components.restart_hooks._async_boot_timestamp",
        return_value="boot-1",
    ):
        await _async_shutdown_job(hass, entry)
        await hass.async_block_till_done()
        # Stage 1 ran the hook but wrote nothing: the marker is still the
        # running one from setup.
        assert events == [{"n": 1}]
        assert entry.runtime_data.pre_results == [
            {"script": "script.probe_pre", "status": "ok"}
        ]
        mid = await RestartHooksStore(hass).async_load()
        assert mid is not None
        assert mid.phase == PHASE_RUNNING

        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()

    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_CLEAN
    assert stored.version == HA_VERSION
    assert stored.boot_timestamp == "boot-1"
    assert stored.pre_results == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_failed_pre_hook_recorded_for_next_startup(
    hass: HomeAssistant,
) -> None:
    """A failing pre hook is recorded in the results saved at FINAL_WRITE.

    The failing script exists but overruns its timeout (F2: only scripts
    that still exist can fail; refs to removed scripts are skipped, never
    run).
    """
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_slow", "script.probe_pre"],
            CONF_PRE_HOOK_TIMEOUT: 10,
            CONF_PRE_TOTAL_TIMEOUT: 40,
        },
    )
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_CLEAN
    assert [result["status"] for result in stored.pre_results] == ["timeout", "ok"]


async def test_cancelled_job_keeps_partial_results(
    hass: HomeAssistant,
) -> None:
    """A cancelled shutdown job keeps finished hooks, not stale results.

    The hook in flight when the job is cancelled never confirmed success, so
    it is recorded as no_confirmation (D12), and the cancellation still
    propagates to the caller.
    """
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_pre", "script.probe_slow"],
            CONF_PRE_HOOK_TIMEOUT: 60,
            CONF_PRE_TOTAL_TIMEOUT: 60,
        },
    )
    data = entry.runtime_data
    data.pre_results = [{"script": "script.stale", "status": "ok"}]
    task = hass.async_create_task(_async_shutdown_job(hass, entry))
    for _ in range(200):
        if len(data.pre_results) == 1:
            break
        await asyncio.sleep(0.05)
    assert len(data.pre_results) == 1
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    await hass.async_block_till_done()
    assert data.pre_results == [
        {"script": "script.probe_pre", "status": "ok"},
        {
            "script": "script.probe_slow",
            "status": "no_confirmation",
            "error": "interrupted before confirmation",
        },
    ]


async def test_save_failure_still_runs_hooks(hass: HomeAssistant) -> None:
    """A failing FINAL_WRITE save must not lose the in-memory results."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    with patch.object(
        entry.runtime_data.store,
        "async_save",
        side_effect=OSError("disk full"),
    ):
        await _async_shutdown_job(hass, entry)
        await hass.async_block_till_done()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
    assert entry.runtime_data.pre_results == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_real_stop_runs_hooks_and_saves_clean(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """End to end: a real hass.async_stop runs the hooks and saves clean."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await hass.async_start()
    await hass.async_block_till_done()
    await hass.async_stop()
    assert events == [{"n": 1}]
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"
    assert stored["pre_results"] == [
        {"script": "script.probe_pre", "status": "ok"}
    ]
    # Entry unload during teardown must not trip the fired FINAL_WRITE remover.
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_real_stop_bounded_by_shutdown_budget(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
) -> None:
    """C2: a real hass.async_stop reaches STOP ~14 s with a 30 s hook.

    The hook is cut by the hard 14 s budget (measured from job start), so
    STOP lands within 15 s plus a small tolerance.
    """
    await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_slow"],
            CONF_PRE_HOOK_TIMEOUT: 60,
            CONF_PRE_TOTAL_TIMEOUT: 60,
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()
    start = time.monotonic()
    await hass.async_stop()
    elapsed = time.monotonic() - start
    assert elapsed >= 13, f"budget wait skipped? stopped in {elapsed:.1f} s"
    assert elapsed < STOP_CAP_SECONDS + STOP_SCHEDULING_TOLERANCE, (
        f"STOP took {elapsed:.1f} s, budget overrun"
    )
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"
    assert stored["pre_results"] == [
        {
            "script": "script.probe_slow",
            "status": "no_confirmation",
            "error": "shutdown budget spent",
        }
    ]


async def test_shutdown_job_ignores_slow_store(
    hass: HomeAssistant,
) -> None:
    """D13: Stage 1 performs no Store write, so a slow disk cannot stall it.

    Codex's 16 s overrun was a slow Stage-1 save plus the full 15 s hook
    wait; with the save gone the job returns on the 14 s budget alone.
    """
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_slow"],
            CONF_PRE_HOOK_TIMEOUT: 60,
            CONF_PRE_TOTAL_TIMEOUT: 60,
        },
    )
    real_save = entry.runtime_data.store.async_save

    async def slow_save(marker: Any) -> None:
        await asyncio.sleep(2)
        await real_save(marker)

    start = time.monotonic()
    with patch.object(entry.runtime_data.store, "async_save", slow_save):
        await _async_shutdown_job(hass, entry)
    elapsed = time.monotonic() - start
    assert elapsed >= 13, f"budget wait skipped? returned in {elapsed:.1f} s"
    assert elapsed < STOP_CAP_SECONDS + STOP_SCHEDULING_TOLERANCE, (
        f"job took {elapsed:.1f} s, budget overrun"
    )
    assert entry.runtime_data.pre_results == [
        {
            "script": "script.probe_slow",
            "status": "no_confirmation",
            "error": "shutdown budget spent",
        }
    ]


async def test_overlapping_shutdown_jobs_run_pre_hooks_once(
    hass: HomeAssistant,
) -> None:
    """W2: two overlapping shutdown job calls share one pre-hook run."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await asyncio.gather(
        _async_shutdown_job(hass, entry), _async_shutdown_job(hass, entry)
    )
    await hass.async_block_till_done()
    assert events == [{"n": 1}]
    assert entry.runtime_data.pre_results == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_overlapping_real_stops_run_pre_hooks_once(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
) -> None:
    """W2 end to end: two overlapping hass.async_stop calls run hooks once."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    await hass.async_start()
    await hass.async_block_till_done()
    first = hass.async_create_task(hass.async_stop())
    await asyncio.sleep(0.5)
    second = hass.async_create_task(hass.async_stop())
    await asyncio.gather(first, second, return_exceptions=True)
    assert events == [{"n": 1}]
    assert hass_storage["restart_hooks"]["data"]["pre_results"] == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_shutdown_during_setup_skips_pre_hooks(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """N3: a shutdown that starts mid-setup logs and skips the pre hooks."""
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    assert entry.runtime_data.setup_complete
    entry.runtime_data.setup_complete = False
    with caplog.at_level(logging.WARNING, logger="custom_components.restart_hooks"):
        await _async_shutdown_job(hass, entry)
    assert "before setup finished" in caplog.text
    assert entry.runtime_data.pre_results == []


async def test_shutdown_before_started_runs_no_startup_work(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
) -> None:
    """B1: a shutdown that begins before STARTED runs no startup work.

    The Stage 1 job sets the integration's own shutdown flag before any
    await; the pending startup sequence sees it and returns before the event
    and before any post hook, while the pre hooks still run. The shutdown
    job is called directly (no real stop, so ``is_stopping`` is never set)
    to prove the integration's own flag is what stops the startup work.
    """
    events: list[Any] = []
    started: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data.get("n"))

    hass.bus.async_listen("probe_ev", _record)
    hass.bus.async_listen(EVENT_RESTART_HOOKS_STARTED, started.append)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_pre": {
                    "sequence": [
                        {"delay": {"milliseconds": 400}},
                        {"event": "probe_ev", "event_data": {"n": "pre_ran"}},
                        *CONFIRM_TAIL,
                    ]
                },
                "probe_post": {
                    "sequence": [
                        {"event": "probe_ev", "event_data": {"n": "post_ran"}},
                        *CONFIRM_TAIL,
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()

    async def slow_boot(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.sleep(0.5)
        return None

    hass.set_state(CoreState.starting)
    with patch(
        "custom_components.restart_hooks.startup._async_boot_timestamp_ready",
        side_effect=slow_boot,
    ):
        entry = await _setup_entry(
            hass,
            {
                CONF_PRE_SCRIPTS: ["script.probe_pre"],
                CONF_POST_SCRIPTS: ["script.probe_post"],
            },
        )
        # The shutdown starts before STARTED; STARTED then fires while the
        # pre hook is still running (the B1 order: post ran at 0.056 s while
        # the pre hook ran 0.003-0.355 s). The integration's own shutdown
        # flag must stop the late startup work; is_stopping is never set
        # here, so only that flag can do it.
        job = hass.async_create_task(_async_shutdown_job(hass, entry))
        await asyncio.sleep(0.1)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        await job
        await hass.async_block_till_done()
        # Final write still happens; the startup work must stay silent.
        hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
        await hass.async_block_till_done()
        # Without the shutdown flag (the bug) the late startup task finishes
        # its boot wait here and runs the post hook plus the started event.
        await asyncio.sleep(1.0)
        await hass.async_block_till_done()
    assert events == ["pre_ran"]
    assert started == []
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"
    assert stored["pre_results"] == [
        {"script": "script.probe_pre", "status": "ok"}
    ]
    assert stored["post_results"] == []
    assert entry.runtime_data.post_results == []


async def test_second_stop_awaits_first_jobs_run(
    hass: HomeAssistant,
) -> None:
    """B2: a second stop during a pre hook awaits the first job's run.

    The second shutdown job shares the first job's bounded run instead of
    starting its own or cutting it: both hooks run once and neither is cut.
    """
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data.get("n"))

    hass.bus.async_listen("probe_ev", _record)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_first": {
                    "sequence": [
                        {"delay": {"milliseconds": 600}},
                        {"event": "probe_ev", "event_data": {"n": "first"}},
                        *CONFIRM_TAIL,
                    ]
                },
                "probe_later": {
                    "sequence": [
                        {"event": "probe_ev", "event_data": {"n": "later"}},
                        *CONFIRM_TAIL,
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_first", "script.probe_later"],
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()
    start = time.monotonic()
    first_stop = hass.async_create_task(hass.async_stop())
    await asyncio.sleep(0.1)
    await hass.async_stop()
    await first_stop
    elapsed = time.monotonic() - start
    # The second stop waited for the ~0.6 s run instead of cutting it.
    assert elapsed >= 0.6, f"second stop did not await the run ({elapsed:.2f} s)"
    assert elapsed < 14, f"run exceeded the budget ({elapsed:.2f} s)"
    assert events == ["first", "later"]


async def test_cancelled_stop_does_not_disarm_later_shutdowns(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
) -> None:
    """N1: cancelling a stop clears the guard; the next stop runs fully."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data.get("n"))

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_slow"],
            CONF_PRE_HOOK_TIMEOUT: 60,
            CONF_PRE_TOTAL_TIMEOUT: 60,
        },
    )
    job = hass.async_create_task(_async_shutdown_job(hass, entry))
    await asyncio.sleep(0.05)
    job.cancel()
    with suppress(asyncio.CancelledError):
        await job
    assert job.cancelled()
    # The guard is cleared: a later shutdown runs the hooks and saves clean.
    hass.config_entries.async_update_entry(
        entry, options={CONF_PRE_SCRIPTS: ["script.probe_pre"]}
    )
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert events == [1]
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    stored = hass_storage["restart_hooks"]["data"]
    assert stored["phase"] == "clean"
    assert stored["pre_results"] == [
        {"script": "script.probe_pre", "status": "ok"}
    ]


async def test_cancelled_future_in_session_starts_fresh_run(
    hass: HomeAssistant,
) -> None:
    """A leftover cancelled shutdown future does not disarm the next stop."""
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data.get("n"))

    hass.bus.async_listen("probe_ev", _record)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_pre": {
                    "sequence": [
                        {"event": "probe_ev", "event_data": {"n": "pre_ran"}},
                        *CONFIRM_TAIL,
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={CONF_PRE_SCRIPTS: ["script.probe_pre"]}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    stale: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    stale.cancel()
    from custom_components.restart_hooks import _owner

    _owner(hass).shutdown_future = stale
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert events == ["pre_ran"]


async def test_renamed_script_hook_still_confirms(
    hass: HomeAssistant,
) -> None:
    """C7: a script renamed after configuration still runs and confirms.

    Options hold the entity registry id (D15), so the rename is resolved at
    run time instead of failing the service call.
    """
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data)

    hass.bus.async_listen("pre_ran", _record)
    entry = await _setup_entry(hass, {CONF_PRE_SCRIPTS: ["script.probe_pre"]})
    registry = er.async_get(hass)
    old_entry = registry.async_get("script.probe_pre")
    assert old_entry is not None
    # The setup migrated the entity id to the registry id (D15).
    assert entry.options[CONF_PRE_SCRIPTS] == [old_entry.id]
    registry.async_update_entity("script.probe_pre", new_entity_id="script.renamed")
    await hass.async_block_till_done()
    await _async_shutdown_job(hass, entry)
    await hass.async_block_till_done()
    assert events == [{"n": 1}]
    assert entry.runtime_data.pre_results == [
        {"script": "script.renamed", "status": "ok"}
    ]


@pytest.mark.parametrize(
    "limit,expected_status", [(13, "timeout"), (15, "no_confirmation")]
)
async def test_slow_turn_off_single_call_and_stop_within_cap(
    hass: HomeAssistant, limit: float, expected_status: str
) -> None:
    """F1: one turn-off per timed-out hook; the job returns by the 15 s cap.

    The turn-off service itself is slow (5 s). With a 13 s hook timeout the
    hook already timed out when the 14 s budget cuts the cleanup, so the
    result stays timeout and no second turn-off fires. With a 15 s hook
    timeout the budget cuts the running hook instead. Either way the real
    stop returns within the cap plus tolerance, with the cleanup finished.
    """
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.probe_slow"],
            CONF_PRE_HOOK_TIMEOUT: limit,
            CONF_PRE_TOTAL_TIMEOUT: 15,
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()

    turn_off_calls: list[tuple[str, float]] = []
    real_unbound = ServiceRegistry.async_call
    job_start = time.monotonic()

    async def _slow_off(
        self: Any, domain: str, service: str, data: Any = None, **kwargs: Any
    ) -> Any:
        if domain == "script" and service == "turn_off":
            turn_off_calls.append(("start", time.monotonic() - job_start))
            try:
                await asyncio.sleep(5)
            finally:
                turn_off_calls.append(("end", time.monotonic() - job_start))
            return None
        return await real_unbound(self, domain, service, data, **kwargs)

    with patch.object(ServiceRegistry, "async_call", _slow_off):
        await hass.async_stop()
    elapsed = time.monotonic() - job_start
    # Let a lingering cleanup finish so the assertion sees it: the fixed
    # code has nothing left running, the bug leaves the second call active.
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()

    assert elapsed < STOP_CAP_SECONDS + STOP_SCHEDULING_TOLERANCE, (
        f"stop took {elapsed:.2f} s"
    )
    assert [phase for phase, _ in turn_off_calls] == ["start", "end"]
    if expected_status == "timeout":
        expected = {
            "script": "script.probe_slow",
            "status": "timeout",
            "error": "timeout",
        }
    else:
        expected = {
            "script": "script.probe_slow",
            "status": "no_confirmation",
            "error": "shutdown budget spent",
        }
    assert entry.runtime_data.pre_results == [expected]


async def test_new_parallel_run_survives_slow_cleanup(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1: no second turn-off during cleanup, so a fresh run survives it.

    A slow-to-stop manual run makes the timed-out hook's turn-off span the
    shutdown budget. The budget cut must not issue another turn-off: the
    hook keeps its timeout and a parallel run started during the cleanup
    completes. The shutdown job is called directly (a real stop would halt
    scripts at STOP anyway); the slow-service and budget assertions are the
    same. Budgets are shrunk so the test runs in seconds.
    """
    monkeypatch.setattr("custom_components.restart_hooks.JOB_HOOK_BUDGET", 6.0)
    events: list[Any] = []

    @callback
    def _record(event: Event) -> None:
        events.append(event.data.get("n"))

    hass.bus.async_listen("probe_ev", _record)

    async def _slow_stop(_call: Any) -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            # A real device call takes a while to abort.
            await asyncio.sleep(3)
            raise

    hass.services.async_register("test_slow", "stop_me", _slow_stop)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "par": {
                    "mode": "parallel",
                    "max": 10,
                    "sequence": [
                        {
                            "choose": [
                                {
                                    "conditions": (
                                        "{{ tag|default('hook') == 'old' }}"
                                    ),
                                    "sequence": [{"action": "test_slow.stop_me"}],
                                }
                            ],
                            "default": [
                                {
                                    "delay": {
                                        "seconds": (
                                            "{{ 2.5 if tag|default('hook') == 'new' else 30 }}"
                                        )
                                    }
                                }
                            ],
                        },
                        {
                            "event": "probe_ev",
                            "event_data": {"n": "{{ tag|default('hook') }}_end"},
                        },
                    ],
                }
            }
        },
    )
    await hass.async_block_till_done()
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.par"],
            CONF_PRE_HOOK_TIMEOUT: 4,
            CONF_PRE_TOTAL_TIMEOUT: 15,
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()
    await hass.services.async_call("script", "par", {"tag": "old"}, blocking=False)
    await asyncio.sleep(0.3)

    turn_off_count = 0
    real_unbound = ServiceRegistry.async_call
    job_start = time.monotonic()

    async def _new_run() -> None:
        await asyncio.sleep(0.3)
        await hass.services.async_call(
            "script", "par", {"tag": "new"}, blocking=False
        )

    async def _spy(
        self: Any, domain: str, service: str, data: Any = None, **kwargs: Any
    ) -> Any:
        nonlocal turn_off_count
        if domain == "script" and service == "turn_off":
            turn_off_count += 1
            hass.async_create_task(_new_run())
        return await real_unbound(self, domain, service, data, **kwargs)

    with patch.object(ServiceRegistry, "async_call", _spy):
        await asyncio.wait_for(
            _async_shutdown_job(hass, entry), timeout=30
        )
    elapsed = time.monotonic() - job_start
    await asyncio.sleep(2.5)
    await hass.async_block_till_done()

    assert elapsed < 9, f"job took {elapsed:.2f} s"
    assert turn_off_count == 1
    assert "new_end" in events
    assert entry.runtime_data.pre_results == [
        {"script": "script.par", "status": "timeout", "error": "timeout"}
    ]


async def test_reload_during_shutdown_keeps_final_write(
    hass: HomeAssistant,
) -> None:
    """F3: a reload during the shutdown keeps the pending FINAL_WRITE write.

    The entry is reloaded while the pre hook is still running. Unload must
    not drop the pending clean-marker write, so the stored marker is clean
    and still carries the completed pre failure.
    """
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "pre": {
                    "sequence": [
                        {"delay": {"milliseconds": 600}},
                        {"variables": {"hook_result": {"ok": False}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                }
            }
        },
    )
    await hass.async_block_till_done()
    entry = await _setup_entry(
        hass,
        {
            CONF_PRE_SCRIPTS: ["script.pre"],
            CONF_PRE_HOOK_TIMEOUT: 10,
            CONF_PRE_TOTAL_TIMEOUT: 15,
        },
    )
    await hass.async_start()
    await hass.async_block_till_done()
    stop = hass.async_create_task(hass.async_stop())
    await asyncio.sleep(0.07)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await asyncio.wait_for(stop, 10)
    stored = await RestartHooksStore(hass).async_load()
    assert stored is not None
    assert stored.phase == PHASE_CLEAN
    assert [result["status"] for result in stored.pre_results] == ["no_confirmation"]
    assert len(stored.outstanding) == 1
