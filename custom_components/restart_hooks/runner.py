"""Run hook scripts in order, each with its own timeout.

Pre-restart hooks run from a Stage 1 shutdown job (never from an
``EVENT_HOMEASSISTANT_STOP`` listener: scripts are stopped there). Post-startup
hooks run after ``EVENT_HOMEASSISTANT_STARTED``. Each hook calls the script
entity's own ``script.<name>`` service with ``blocking=True``, which waits for
the script run to finish. A hook that fails or overruns its timeout is
recorded and never stops the other hooks.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant, split_entity_id

STATUS_OK: str = "ok"
STATUS_TIMEOUT: str = "timeout"
STATUS_ERROR: str = "error"
STATUS_SKIPPED: str = "skipped"

LOG = logging.getLogger(__name__)


async def async_run_hooks(
    hass: HomeAssistant,
    scripts: list[str],
    *,
    per_hook_timeout: float,
    total_timeout: float | None = None,
    variables: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run scripts in order and return one result dict per script.

    ``total_timeout`` caps the whole run; hooks left when the budget is spent
    are recorded as skipped.
    """
    results: list[dict[str, Any]] = []
    deadline: float | None = None
    if total_timeout is not None:
        deadline = time.monotonic() + total_timeout
    for entity_id in scripts:
        timeout = per_hook_timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                results.append(
                    {
                        "script": entity_id,
                        "status": STATUS_SKIPPED,
                        "error": "total budget exhausted",
                    }
                )
                continue
            timeout = min(timeout, remaining)
        results.append(
            await _async_run_one_hook(hass, entity_id, timeout, variables)
        )
    return results


async def _async_run_one_hook(
    hass: HomeAssistant,
    entity_id: str,
    timeout: float,
    variables: dict[str, Any] | None,
) -> dict[str, Any]:
    """Run one hook script and wait for it to finish."""
    try:
        service = split_entity_id(entity_id)[1]
    except (ValueError, AttributeError) as err:
        LOG.warning("Restart hook %s is not a valid script entity: %s", entity_id, err)
        return {"script": entity_id, "status": STATUS_ERROR, "error": str(err)}
    try:
        async with asyncio.timeout(timeout):
            await hass.services.async_call(
                "script", service, dict(variables or {}), blocking=True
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
    return {"script": entity_id, "status": STATUS_OK}
