"""Repairs issues for failed hooks and unclean shutdowns (D8)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant, split_entity_id
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)

from .const import DOMAIN
from .runner import (
    STATUS_ALREADY_RUNNING,
    STATUS_ERROR,
    STATUS_NO_CONFIRMATION,
    STATUS_OK,
    STATUS_TIMEOUT,
)

LOG = logging.getLogger(__name__)

# Hooks that failed, timed out, never confirmed success or never ran because
# the script was already running get an issue. A skipped hook (total budget
# spent) neither raises nor clears: it never ran, so there is nothing to
# forgive, and the aggregate status sensor already shows failed.
_FAILED_STATUSES = frozenset(
    {STATUS_ERROR, STATUS_TIMEOUT, STATUS_ALREADY_RUNNING, STATUS_NO_CONFIRMATION}
)


def _issue_id(hook: str, entity_id: str) -> str:
    """Return the Repairs issue id for one hook (D8: pre_<script>)."""
    try:
        script = split_entity_id(entity_id)[1]
    except (ValueError, AttributeError):
        script = entity_id.replace(".", "_")
    return f"{hook}_{script}"


def _when(result: dict[str, Any], fallback: str) -> str:
    return str(result.get("at", fallback))


def raise_hook_issues(
    hass: HomeAssistant,
    hook: str,
    results: list[dict[str, Any]],
    when: str,
) -> None:
    """Raise one warning issue per failed hook; clear issues for fixed hooks.

    A skipped hook leaves existing issues untouched.
    """
    for result in results:
        entity_id = str(result.get("script", "unknown"))
        issue_id = _issue_id(hook, entity_id)
        status = result.get("status")
        if status in _FAILED_STATUSES:
            error = str(result.get("error", "unknown error"))
            LOG.warning(
                "Restart Hooks %s hook %s failed (%s); raising Repairs issue",
                hook,
                entity_id,
                error,
            )
            async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                is_persistent=False,
                severity=IssueSeverity.WARNING,
                translation_key=f"{hook}_hook_failed",
                translation_placeholders={
                    "script": entity_id,
                    "error": error,
                    "when": _when(result, when),
                },
            )
        elif status == STATUS_OK:
            async_delete_issue(hass, DOMAIN, issue_id)


def raise_unclean_issue(hass: HomeAssistant, when: str | None) -> None:
    """Raise the unclean-shutdown issue (U3).

    The plan calls for info severity, but this Home Assistant release only
    offers critical/error/warning, so warning is used.
    """
    LOG.warning("Restart Hooks: previous shutdown was unclean; raising Repairs issue")
    async_create_issue(
        hass,
        DOMAIN,
        "unclean_shutdown",
        is_fixable=False,
        is_persistent=True,
        severity=IssueSeverity.WARNING,
        translation_key="unclean_shutdown",
        translation_placeholders={"when": when or "unknown"},
    )
