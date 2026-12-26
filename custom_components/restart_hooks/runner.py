"""Run hook scripts in order, each with its own timeout.

Pre-restart hooks run from a Stage 1 shutdown job (never from an
``EVENT_HOMEASSISTANT_STOP`` listener: scripts are stopped there). Post-startup
hooks run after ``EVENT_HOMEASSISTANT_STARTED``. Each hook calls the script
entity's own ``script.<name>`` service with ``blocking=True``, which waits for
the script run to finish. The service name is the script's config key
(entity registry unique id), so renamed script entities keep working. A hook
that fails, is already running, or overruns its timeout is recorded and never
stops the other hooks.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant, split_entity_id
from homeassistant.helpers import entity_registry as er

STATUS_OK: str = "ok"
STATUS_TIMEOUT: str = "timeout"
STATUS_ERROR: str = "error"
STATUS_SKIPPED: str = "skipped"
STATUS_ALREADY_RUNNING: str = "already_running"

LOG = logging.getLogger(__name__)


async def async_run_hooks(
    hass: HomeAssistant,
    scripts: list[str],
    *,
    per_hook_timeout: float,
    total_timeout: float | None = None,
    variables: dict[str, Any] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Run scripts in order and return one result dict per script.

    ``total_timeout`` caps the whole run; hooks left when the budget is spent
    are recorded as skipped. ``progress`` is called with each result as soon
    as its hook ends, so a cancelled run still keeps partial results.
    """
    results: list[dict[str, Any]] = []
    deadline: float | None = None
    if total_timeout is not None:
        deadline = time.monotonic() + total_timeout

    def _record(result: dict[str, Any]) -> None:
        results.append(result)
        if progress is not None:
            progress(result)

    for entity_id in scripts:
        timeout = per_hook_timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _record(
                    {
                        "script": entity_id,
                        "status": STATUS_SKIPPED,
                        "error": "total budget exhausted",
                    }
                )
                continue
            timeout = min(timeout, remaining)
        _record(await _async_run_one_hook(hass, entity_id, timeout, variables))
    return results


def _resolve_service(hass: HomeAssistant, entity_id: str) -> tuple[str, str]:
    """Return the (domain, service) that runs the hook.

    Script services are registered under the script's config key, which is
    the entity registry unique id and does not change when the entity is
    renamed. Without a registry entry, fall back to the entity object id.
    """
    domain, object_id = split_entity_id(entity_id)
    if domain != "script":
        return domain, object_id
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.unique_id:
        return domain, entry.unique_id
    return domain, object_id


def _last_triggered(hass: HomeAssistant, entity_id: str) -> Any:
    """Return the script's last_triggered attribute, or None."""
    state = hass.states.get(entity_id)
    if state is None:
        return None
    return state.attributes.get("last_triggered")


async def _async_run_one_hook(
    hass: HomeAssistant,
    entity_id: str,
    timeout: float,
    variables: dict[str, Any] | None,
) -> dict[str, Any]:
    """Run one hook script and wait for it to finish."""
    try:
        domain, service = _resolve_service(hass, entity_id)
    except (ValueError, AttributeError) as err:
        LOG.warning("Restart hook %s is not a valid script entity: %s", entity_id, err)
        return {"script": entity_id, "status": STATUS_ERROR, "error": str(err)}
    watch_run = domain == "script"
    triggered_before = _last_triggered(hass, entity_id) if watch_run else None
    try:
        async with asyncio.timeout(timeout):
            await hass.services.async_call(
                domain, service, dict(variables or {}), blocking=True
            )
    except TimeoutError:
        LOG.warning(
            "Restart hook %s timed out after %s seconds and was cancelled",
            entity_id,
            timeout,
        )
        return {"script": entity_id, "status": STATUS_TIMEOUT, "error": "timeout"}
    except Exception as err:  # noqa: BLE001 - one bad hook never stops the others
        LOG.warning("Restart hook %s failed: %s", entity_id, err)
        return {"script": entity_id, "status": STATUS_ERROR, "error": str(err)}
    if watch_run and _last_triggered(hass, entity_id) == triggered_before:
        # The call returned without starting a run: a single-mode script that
        # is already running. Record it instead of reporting a false ok.
        LOG.warning(
            "Restart hook %s is already running; no new run started", entity_id
        )
        return {
            "script": entity_id,
            "status": STATUS_ALREADY_RUNNING,
            "error": "already running",
        }
    return {"script": entity_id, "status": STATUS_OK}
