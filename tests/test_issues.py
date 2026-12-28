"""Tests for Repairs issue creation and clearing (D8, V1, D14)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.restart_hooks.const import DOMAIN
from custom_components.restart_hooks.issues import (
    drop_hook_failure,
    hook_issue_id,
    prune_outstanding,
    raise_hook_issues,
    raise_outstanding_issues,
    raise_unclean_issue,
    reconcile_outstanding,
    sweep_stale_hook_issues,
)


def _get(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).issues.get((DOMAIN, issue_id))


async def test_hook_failure_raises_warning_issue(hass: HomeAssistant) -> None:
    """A failed hook raises one warning issue with the error and time."""
    raise_hook_issues(
        hass,
        "pre",
        [
            {
                "script": "script.probe_one",
                "status": "timeout",
                "error": "timeout",
            }
        ],
        "2026-01-01T00:00:00+00:00",
    )
    await hass.async_block_till_done()
    issue = _get(hass, "pre_probe_one")
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert not issue.is_persistent
    assert issue.translation_placeholders["script"] == "script.probe_one"
    assert issue.translation_placeholders["error"] == "timeout"


async def test_hook_success_clears_issue(hass: HomeAssistant) -> None:
    """A hook that passes again clears its issue."""
    raise_hook_issues(
        hass,
        "post",
        [{"script": "script.probe_one", "status": "error", "error": "boom"}],
        "2026-01-01T00:00:00+00:00",
    )
    await hass.async_block_till_done()
    assert _get(hass, "post_probe_one") is not None
    raise_hook_issues(
        hass,
        "post",
        [{"script": "script.probe_one", "status": "ok"}],
        "2026-01-01T00:00:00+00:00",
    )
    await hass.async_block_till_done()
    assert _get(hass, "post_probe_one") is None


async def test_skipped_hook_leaves_issue_untouched(
    hass: HomeAssistant,
) -> None:
    """A skipped hook neither raises nor clears an issue."""
    raise_hook_issues(
        hass,
        "pre",
        [{"script": "script.probe_one", "status": "error", "error": "boom"}],
        "2026-01-01T00:00:00+00:00",
    )
    await hass.async_block_till_done()
    assert _get(hass, "pre_probe_one") is not None
    raise_hook_issues(
        hass,
        "pre",
        [{"script": "script.probe_one", "status": "skipped"}],
        "2026-01-01T00:00:00+00:00",
    )
    await hass.async_block_till_done()
    assert _get(hass, "pre_probe_one") is not None
    raise_hook_issues(
        hass,
        "pre",
        [{"script": "script.probe_two", "status": "skipped"}],
        "2026-01-01T00:00:00+00:00",
    )
    await hass.async_block_till_done()
    assert _get(hass, "pre_probe_two") is None


def test_reconcile_keeps_failures_until_ok() -> None:
    """The outstanding map keeps failures, clears on ok, ignores skipped."""
    refs = ["id-one", "id-two", "id-three"]
    failed = [
        {"script": "script.one", "status": "timeout", "error": "timeout"},
        {"script": "script.two", "status": "error", "error": "boom"},
        {"script": "script.three", "status": "skipped"},
    ]
    outstanding = reconcile_outstanding({}, "pre", refs, failed)
    assert set(outstanding) == {"pre:id-one", "pre:id-two"}
    assert outstanding["pre:id-one"]["error"] == "timeout"
    # Shorter results (cancelled run) pair the finished hooks in order.
    outstanding = reconcile_outstanding(
        outstanding, "pre", refs, [failed[0]]
    )
    assert set(outstanding) == {"pre:id-one", "pre:id-two"}
    cleared = reconcile_outstanding(
        outstanding,
        "pre",
        refs,
        [
            {"script": "script.one", "status": "ok"},
            {"script": "script.two", "status": "skipped"},
            {"script": "script.three", "status": "skipped"},
        ],
    )
    assert set(cleared) == {"pre:id-two"}


async def test_hook_issue_id_uses_stable_registry_id(
    hass: HomeAssistant,
) -> None:
    """B6: issue ids use the registry id, so renames keep the same issue."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(
        hass,
        "script",
        {"script": {"issue_probe": {"sequence": [{"delay": {"seconds": 1}}]}}},
    )
    await hass.async_block_till_done()
    registry_entry = er.async_get(hass).async_get("script.issue_probe")
    assert registry_entry is not None
    registry_id = registry_entry.id
    assert hook_issue_id(hass, "post", "script.issue_probe") == f"post_{registry_id}"
    assert hook_issue_id(hass, "post", registry_id) == f"post_{registry_id}"
    # Renaming the entity keeps the same issue id.
    er.async_get(hass).async_update_entity(
        "script.issue_probe", new_entity_id="script.issue_renamed"
    )
    await hass.async_block_till_done()
    assert hook_issue_id(hass, "post", "script.issue_renamed") == f"post_{registry_id}"
    assert hook_issue_id(hass, "post", registry_id) == f"post_{registry_id}"
    # Unknown refs fall back to the entity-id scheme.
    assert hook_issue_id(hass, "pre", "script.ghost") == "pre_ghost"
    assert hook_issue_id(hass, "pre", "not-an-entity") == "pre_not-an-entity"


async def test_outstanding_reraises_after_registry_loss(
    hass: HomeAssistant,
) -> None:
    """C6: failures survive a serialized + reloaded issue registry.

    The registry entry is dropped (as happens across restarts for
    non-persistent issues); re-raising from the Store map brings it back.
    """
    outstanding: dict[str, dict[str, Any]] = {
        "pre:script.x": {
            "script": "script.x",
            "status": "timeout",
            "error": "timeout",
            "at": "then",
        }
    }
    raise_outstanding_issues(hass, outstanding)
    await hass.async_block_till_done()
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, "pre_x") is not None
    raw = reg._data_to_save()
    fresh = ir.IssueRegistry(hass)
    with patch.object(fresh._store, "async_load", return_value=raw):
        await fresh._async_load()
    with patch.object(ir, "async_get", return_value=fresh):
        # A skipped hook leaves the reloaded issue untouched (still hollow).
        raise_hook_issues(
            hass,
            "pre",
            [{"script": "script.x", "status": "skipped"}],
            "now",
        )
        issue = fresh.async_get_issue(DOMAIN, "pre_x")
        assert issue is not None
        assert not issue.active
        # Re-raising from the Store map restores the live issue.
        raise_outstanding_issues(hass, outstanding)
        issue = fresh.async_get_issue(DOMAIN, "pre_x")
        assert issue is not None
        assert issue.active
        assert issue.translation_placeholders["error"] == "timeout"
        # ... and losing the registry entry does not lose the failure:
        # the Store map re-raises it.
        ir.async_delete_issue(hass, DOMAIN, "pre_x")
        raise_outstanding_issues(hass, outstanding)
        assert fresh.async_get_issue(DOMAIN, "pre_x") is not None


async def test_unclean_issue_is_persistent(hass: HomeAssistant) -> None:
    """An unclean startup raises the persistent unclean issue (U3).

    Warning, not info: this Home Assistant release has no info severity.
    """
    raise_unclean_issue(hass, "2026-01-01T00:00:00+00:00")
    await hass.async_block_till_done()
    issue = _get(hass, "unclean_shutdown")
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_persistent
    assert not issue.is_fixable


async def test_outstanding_writers_rebind_never_mutate(
    hass: HomeAssistant,
) -> None:
    """Every outstanding writer returns a new map (rebind invariant).

    The fix-flow restore tells a newer outcome apart from the map it
    popped from by object identity, so no writer may mutate in place —
    including drops for disabled/deleted hooks.
    """
    original = {
        "pre:abc": {
            "script": "script.abc",
            "status": "timeout",
            "error": "timeout",
            "at": "2026-01-01T00:00:00+00:00",
        },
    }

    reconciled = reconcile_outstanding(
        original,
        "pre",
        ["abc"],
        [{"script": "script.abc", "status": "ok"}],
    )
    assert reconciled is not original
    assert reconciled == {}
    assert original["pre:abc"]["status"] == "timeout"

    pruned = prune_outstanding(hass, original, [], [], set())
    assert pruned is not original
    assert pruned == {}
    assert "pre:abc" in original

    dropped = drop_hook_failure(hass, original, "pre", "abc", "disabled")
    assert dropped is not original
    assert dropped == {}
    assert "pre:abc" in original


async def test_sweep_keeps_just_raised_entity_id_issue(
    hass: HomeAssistant,
) -> None:
    """The sweep uses the raise path's ids (note): no self-deletion.

    An outstanding failure keyed by an unmigrated dotted ref raises under
    the entity-id scheme; the sweep must keep that just-raised issue while
    still removing a genuinely stale one.
    """
    outstanding = {
        "pre:script.ghost2": {
            "script": "script.ghost2",
            "status": "timeout",
            "error": "timeout",
            "at": "2026-01-01T00:00:00+00:00",
        },
    }
    raise_outstanding_issues(hass, outstanding)
    await hass.async_block_till_done()
    assert _get(hass, "pre_ghost2") is not None
    ir.async_create_issue(
        hass,
        DOMAIN,
        "pre_stale",
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="pre_hook_failed",
        translation_placeholders={
            "script": "script.stale",
            "error": "timeout",
            "when": "then",
        },
    )
    sweep_stale_hook_issues(hass, outstanding)
    assert _get(hass, "pre_ghost2") is not None
    assert _get(hass, "pre_stale") is None
