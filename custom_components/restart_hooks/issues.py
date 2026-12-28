"""Repairs issues for failed hooks and unclean shutdowns (D8)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant, split_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .runner import (
    STATUS_ALREADY_RUNNING,
    STATUS_ERROR,
    STATUS_NO_CONFIRMATION,
    STATUS_OK,
    STATUS_TIMEOUT,
    hook_script_gone,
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


def hook_issue_id(hass: HomeAssistant, hook: str, ref: str) -> str:
    """Return the stable Repairs issue id for one hook (B6).

    The id uses the entity registry id, so renames keep the same issue and a
    later success clears it. Refs that are not in the registry (stale entity
    ids, non-script services) fall back to the entity-id scheme.
    """
    stable = ref
    if "." in ref:
        entry = er.async_get(hass).async_get(ref)
        if entry is not None:
            stable = entry.id
    try:
        script = split_entity_id(stable)[1]
    except (ValueError, AttributeError):
        script = stable.replace(".", "_")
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
        issue_id = hook_issue_id(hass, hook, entity_id)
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
                is_fixable=True,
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


def outstanding_key(hook: str, ref: str) -> str:
    """Return the Store key for one hook's outstanding failure (D14)."""
    return f"{hook}:{ref}"


def reconcile_outstanding(
    outstanding: dict[str, dict[str, Any]],
    hook: str,
    refs: list[str],
    results: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge hook results into the outstanding-failures map (D14).

    A hook that ran ok clears its entry; a failed, timed-out, unconfirmed or
    already-running hook stores its latest failure; a skipped hook changes
    nothing. ``refs`` and ``results`` are paired in order. Returns a new map.
    """
    updated = dict(outstanding)
    # Lengths can differ when a run is cancelled mid-hook; zip pairs the
    # hooks that actually finished, in order.
    for ref, result in zip(refs, results, strict=False):
        key = outstanding_key(hook, ref)
        status = result.get("status")
        if status == STATUS_OK:
            updated.pop(key, None)
        elif status in _FAILED_STATUSES:
            updated[key] = {
                "script": str(result.get("script", ref)),
                "status": str(status),
                "error": str(result.get("error", "unknown error")),
                "at": dt_util.utcnow().isoformat(),
            }
    return updated


def raise_outstanding_issues(
    hass: HomeAssistant, outstanding: dict[str, dict[str, Any]]
) -> None:
    """Re-raise a Repairs issue for every outstanding failure (D14).

    Integration issues are not persistent across restarts, so the Store map
    is the source of truth: every startup re-raises whatever is still open.
    """
    for key, item in outstanding.items():
        hook, _, ref = key.partition(":")
        if hook not in ("pre", "post"):
            continue
        entity_id = str(item.get("script", "unknown"))
        error = str(item.get("error", "unknown error"))
        LOG.warning(
            "Restart Hooks %s hook %s failing (%s); raising Repairs issue",
            hook,
            entity_id,
            error,
        )
        async_create_issue(
            hass,
            DOMAIN,
            hook_issue_id(hass, hook, ref),
            is_fixable=True,
            is_persistent=False,
            severity=IssueSeverity.WARNING,
            translation_key=f"{hook}_hook_failed",
            translation_placeholders={
                "script": entity_id,
                "error": error,
                "when": str(item.get("at", "unknown")),
            },
        )


def prune_outstanding(
    hass: HomeAssistant,
    outstanding: dict[str, dict[str, Any]],
    pre_refs: list[str],
    post_refs: list[str],
    script_keys: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Drop outstanding failures for hooks that are gone (D16, D18).

    A failure is kept only while its hook is still configured (in this
    startup's pre/post refs) and its script still exists. Deletion needs
    positive config proof (``script_keys`` from
    :func:`runner._async_script_config_keys`): a missing service with a
    live entry is transient without it. A disabled script counts as gone
    too. Pruned failures have their Repairs issue deleted; they are not
    re-raised.
    """
    kept: dict[str, dict[str, Any]] = {}
    for key, item in outstanding.items():
        hook, _, ref = key.partition(":")
        configured = pre_refs if hook == "pre" else post_refs if hook == "post" else []
        if ref in configured and not hook_script_gone(hass, ref, script_keys):
            kept[key] = item
            continue
        LOG.info(
            "Restart Hooks: dropping outstanding %s failure for removed hook",
            key,
        )
        async_delete_issue(hass, DOMAIN, hook_issue_id(hass, hook, ref))
    return kept


def drop_hook_failure(
    hass: HomeAssistant,
    outstanding: dict[str, dict[str, Any]],
    hook: str,
    ref: str,
    reason: str,
) -> dict[str, dict[str, Any]]:
    """Drop one hook's outstanding failure and Repairs issue (P2/P3 gate).

    Used when a dispatch skips a hook whose script is gone or disabled
    (``reason`` is ``"deleted"``, ``"disabled"`` or ``"removed"``): the hook
    never ran, so nothing new is recorded. Returns a new map without the
    key; callers must rebind ``data.outstanding`` to the result. Every
    outstanding update (reconcile, prune, drop, migration) rebinds rather
    than mutating in place — the fix-flow restore relies on that to tell
    a newer outcome apart from the map it popped from.
    """
    key = f"{hook}:{ref}"
    updated = {k: v for k, v in outstanding.items() if k != key}
    LOG.info(
        "Restart Hooks: skipping %s hook %s (%s)",
        hook,
        ref,
        reason,
    )
    async_delete_issue(hass, DOMAIN, hook_issue_id(hass, hook, ref))
    return updated


def sweep_stale_hook_issues(
    hass: HomeAssistant, outstanding: dict[str, dict[str, Any]]
) -> None:
    """Delete hook issues that no outstanding failure explains (B6).

    Issue ids moved to the stable registry-id scheme; entity-id-based
    leftovers from earlier versions (including renamed hooks that now report
    under their registry id) match nothing and are removed. The unclean
    issue is never touched. The expected set uses the same id helper as
    the raise path, so a just-raised issue for an unmigrated dotted ref is
    never swept (the helper falls back to the entity-id scheme for those).
    """
    expected = set()
    for key in outstanding:
        hook, _, ref = key.partition(":")
        if hook in ("pre", "post"):
            expected.add(hook_issue_id(hass, hook, ref))
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain != DOMAIN:
            continue
        if not (issue_id.startswith("pre_") or issue_id.startswith("post_")):
            continue
        if issue_id not in expected:
            async_delete_issue(hass, domain, issue_id)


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
