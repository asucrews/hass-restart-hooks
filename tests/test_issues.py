"""Tests for Repairs issue creation and clearing (D8, V1)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.restart_hooks.const import DOMAIN
from custom_components.restart_hooks.issues import (
    raise_hook_issues,
    raise_unclean_issue,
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
