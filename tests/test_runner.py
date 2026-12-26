"""Tests for the hook runner: order, isolation, timeouts and the wait proof."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.restart_hooks.runner import async_run_hooks

SIGNALS: dict[str, list[Any]] = {}


def _reset_signals() -> None:
    SIGNALS["events"] = []


CONFIRM_TAIL = [
    {"variables": {"hook_result": {"ok": True}}},
    {"stop": "done", "response_variable": "hook_result"},
]


async def _setup_hook_scripts(hass: HomeAssistant) -> None:
    """Set up probe scripts. Placeholders only; no real devices."""
    _reset_signals()

    @callback
    def _record(event: Event) -> None:
        # Callback, not a plain lambda: callbacks run in the event loop in
        # order, while plain listeners may run in the executor and reorder.
        SIGNALS["events"].append(event.data.get("n"))

    hass.bus.async_listen("hook_probe", _record)
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "probe_one": {
                    "sequence": [
                        {"event": "hook_probe", "event_data": {"n": 1}},
                        *CONFIRM_TAIL,
                    ]
                },
                "probe_two": {
                    "sequence": [
                        {"event": "hook_probe", "event_data": {"n": 2}},
                        *CONFIRM_TAIL,
                    ]
                },
                "probe_three": {
                    "sequence": [
                        {"event": "hook_probe", "event_data": {"n": 3}},
                        *CONFIRM_TAIL,
                    ]
                },
                "probe_slow": {
                    "sequence": [
                        {"delay": {"seconds": 2}},
                        {"event": "hook_probe", "event_data": {"n": "slow"}},
                        *CONFIRM_TAIL,
                    ]
                },
                "probe_broken": {
                    "sequence": [
                        {"service": "no_such_domain.no_such_service"},
                    ]
                },
                "probe_plain": {
                    "sequence": [
                        {"event": "hook_probe", "event_data": {"n": "plain"}},
                    ]
                },
                "probe_denied": {
                    "sequence": [
                        {"variables": {"hook_result": {"ok": False}}},
                        {"stop": "done", "response_variable": "hook_result"},
                    ]
                },
                "probe_abort": {"sequence": [{"stop": "boom", "error": True}]},
                "probe_wait_nocontinue": {
                    "sequence": [
                        {
                            "wait_for_trigger": {
                                "platform": "state",
                                "entity_id": "input_boolean.never_here",
                                "to": "on",
                            },
                            "timeout": {"seconds": 1},
                            "continue_on_timeout": False,
                        },
                    ]
                },
                "probe_slow_long": {
                    "sequence": [
                        {"delay": {"seconds": 30}},
                        {"event": "hook_probe", "event_data": {"n": "long"}},
                        *CONFIRM_TAIL,
                    ]
                },
            }
        },
    )
    await hass.async_block_till_done()


async def test_hooks_run_in_order(hass: HomeAssistant) -> None:
    """Hooks run one at a time, in the configured order."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass,
        ["script.probe_two", "script.probe_one", "script.probe_three"],
        per_hook_timeout=10,
    )
    assert [result["status"] for result in results] == ["ok", "ok", "ok"]
    assert SIGNALS["events"] == [2, 1, 3]


async def test_failing_hook_does_not_stop_others(hass: HomeAssistant) -> None:
    """One bad hook is recorded and the rest still run."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass,
        ["script.probe_broken", "script.probe_one"],
        per_hook_timeout=10,
    )
    assert results[0]["status"] == "error"
    assert results[0]["script"] == "script.probe_broken"
    assert "error" in results[0]
    assert results[1]["status"] == "ok"
    assert SIGNALS["events"] == [1]


async def test_slow_hook_times_out_and_next_runs(hass: HomeAssistant) -> None:
    """A hook past its timeout is cancelled and recorded; the next hook runs."""
    await _setup_hook_scripts(hass)
    started = time.monotonic()
    results = await async_run_hooks(
        hass,
        ["script.probe_slow", "script.probe_one"],
        per_hook_timeout=0.5,
    )
    elapsed = time.monotonic() - started
    assert results[0]["status"] == "timeout"
    assert results[1]["status"] == "ok"
    assert elapsed < 2.0
    # The slow run was cancelled: its trailing event never fires.
    await hass.async_block_till_done()
    await asyncio.sleep(2.2)
    assert "slow" not in SIGNALS["events"]
    assert SIGNALS["events"] == [1]


async def test_total_cap_skips_remaining_hooks(hass: HomeAssistant) -> None:
    """The total budget caps the whole run; leftover hooks are skipped."""
    await _setup_hook_scripts(hass)
    started = time.monotonic()
    results = await async_run_hooks(
        hass,
        ["script.probe_one", "script.probe_slow", "script.probe_two"],
        per_hook_timeout=10,
        total_timeout=0.6,
    )
    elapsed = time.monotonic() - started
    assert [result["status"] for result in results] == ["ok", "timeout", "skipped"]
    assert elapsed < 2.0
    assert SIGNALS["events"] == [1]


async def test_call_waits_for_script_run_to_finish(hass: HomeAssistant) -> None:
    """The script entity service call returns only after the run finishes.

    This proves the plan's key claim: calling ``script.<name>`` with
    ``blocking=True`` waits for the run, so pre hooks really complete inside
    the shutdown window instead of just being started.
    """
    await _setup_hook_scripts(hass)
    started = time.monotonic()
    results = await async_run_hooks(
        hass, ["script.probe_slow"], per_hook_timeout=10
    )
    elapsed = time.monotonic() - started
    assert results == [
        {"script": "script.probe_slow", "status": "ok"},
    ]
    assert elapsed >= 1.9
    assert SIGNALS["events"] == ["slow"]


@pytest.mark.parametrize("entity_id", ["not_a_script", "script.missing_hook"])
async def test_unknown_or_invalid_hook_is_error(
    hass: HomeAssistant, entity_id: str
) -> None:
    """Unknown and malformed hook ids are recorded, not raised."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass, [entity_id, "script.probe_one"], per_hook_timeout=10
    )
    assert results[0]["status"] == "error"
    assert results[1]["status"] == "ok"


async def test_renamed_script_entity_still_runs(hass: HomeAssistant) -> None:
    """A renamed script entity resolves to its config-key service."""
    await _setup_hook_scripts(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(
        "script.probe_one", new_entity_id="script.renamed_one"
    )
    await hass.async_block_till_done()
    assert hass.states.get("script.renamed_one") is not None
    results = await async_run_hooks(
        hass, ["script.renamed_one"], per_hook_timeout=10
    )
    assert results == [{"script": "script.renamed_one", "status": "ok"}]
    assert SIGNALS["events"] == [1]


async def test_already_running_hook_is_recorded(hass: HomeAssistant) -> None:
    """A single-mode script that is already running is not reported as ok."""
    await _setup_hook_scripts(hass)
    task = hass.async_create_task(
        hass.services.async_call("script", "probe_slow", {}, blocking=True)
    )
    for _ in range(100):
        state = hass.states.get("script.probe_slow")
        if state is not None and state.state == "on":
            break
        await asyncio.sleep(0.05)
    assert hass.states.get("script.probe_slow").state == "on"
    started = time.monotonic()
    results = await async_run_hooks(
        hass, ["script.probe_slow"], per_hook_timeout=10
    )
    elapsed = time.monotonic() - started
    assert results == [
        {
            "script": "script.probe_slow",
            "status": "already_running",
            "error": "already running",
        }
    ]
    # The second call returned without running, not after the 2 s delay.
    assert elapsed < 2.0
    task.cancel()
    await hass.async_block_till_done()


async def test_no_response_is_no_confirmation(hass: HomeAssistant) -> None:
    """A script without a response variable is not ok (D12)."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass, ["script.probe_plain"], per_hook_timeout=10
    )
    assert results == [
        {
            "script": "script.probe_plain",
            "status": "no_confirmation",
            "error": "no confirmation",
        }
    ]
    assert SIGNALS["events"] == ["plain"]


async def test_ok_false_is_no_confirmation(hass: HomeAssistant) -> None:
    """A response with ok: false is not ok (D12)."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass, ["script.probe_denied"], per_hook_timeout=10
    )
    assert results[0]["status"] == "no_confirmation"


async def test_aborted_script_is_no_confirmation(
    hass: HomeAssistant,
) -> None:
    """A script stopped with error returns no response, never ok (D12)."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass, ["script.probe_abort"], per_hook_timeout=10
    )
    assert results == [
        {
            "script": "script.probe_abort",
            "status": "no_confirmation",
            "error": "no confirmation",
        }
    ]


async def test_wait_timeout_without_continue_is_no_confirmation(
    hass: HomeAssistant,
) -> None:
    """A wait_for_trigger timeout with continue_on_timeout false is never ok."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass, ["script.probe_wait_nocontinue"], per_hook_timeout=10
    )
    assert results == [
        {
            "script": "script.probe_wait_nocontinue",
            "status": "no_confirmation",
            "error": "no confirmation",
        }
    ]


async def test_internally_cancelled_hook_is_no_confirmation(
    hass: HomeAssistant,
) -> None:
    """A CancelledError that is not the job's is recorded, job continues."""
    from homeassistant.core import ServiceRegistry

    await _setup_hook_scripts(hass)

    real_call = ServiceRegistry.async_call
    calls = 0

    async def flaky_call(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncio.CancelledError("inner cancel")
        return await real_call(self, *args, **kwargs)

    with patch.object(
        ServiceRegistry, "async_call", autospec=True, side_effect=flaky_call
    ):
        results = await async_run_hooks(
            hass, ["script.probe_one", "script.probe_two"], per_hook_timeout=10
        )
    assert [result["status"] for result in results] == ["no_confirmation", "ok"]
    assert SIGNALS["events"] == [2]


async def test_abort_skips_hooks_without_running(
    hass: HomeAssistant,
) -> None:
    """When abort is set (stopping), hooks are skipped, never run (C3)."""
    await _setup_hook_scripts(hass)
    results = await async_run_hooks(
        hass,
        ["script.probe_one", "script.probe_two"],
        per_hook_timeout=10,
        abort=lambda: True,
    )
    assert results == [
        {
            "script": "script.probe_one",
            "status": "skipped",
            "error": "aborted: stopping",
        },
        {
            "script": "script.probe_two",
            "status": "skipped",
            "error": "aborted: stopping",
        },
    ]
    assert SIGNALS["events"] == []


async def test_stopped_hook_is_no_confirmation_and_next_runs(
    hass: HomeAssistant,
) -> None:
    """A hook stopped from the outside does not cancel the job (C5)."""
    await _setup_hook_scripts(hass)
    task = hass.async_create_task(
        async_run_hooks(
            hass,
            ["script.probe_slow_long", "script.probe_one"],
            per_hook_timeout=30,
        )
    )
    for _ in range(100):
        state = hass.states.get("script.probe_slow_long")
        if state is not None and state.state == "on":
            break
        await asyncio.sleep(0.05)
    assert hass.states.get("script.probe_slow_long").state == "on"
    await hass.services.async_call(
        "script", "turn_off", {"entity_id": "script.probe_slow_long"}, blocking=True
    )
    results = await task
    assert [result["status"] for result in results] == [
        "no_confirmation",
        "ok",
    ]
    assert SIGNALS["events"] == [1]
