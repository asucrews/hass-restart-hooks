"""Run hook scripts in order, each with its own timeout.

Pre-restart hooks run from a Stage 1 shutdown job (never from an
``EVENT_HOMEASSISTANT_STOP`` listener: scripts are stopped there). Post-startup
hooks run after ``EVENT_HOMEASSISTANT_STARTED``. Each hook calls the script
entity's own ``script.<name>`` service with ``blocking=True``, which waits for
the script run to finish. The service name is the script's config key
(entity registry unique id), so renamed script entities keep working.

Success contract (D12, B3): a hook is ``ok`` only if the script call returns
a service response whose ``ok`` field is exactly ``True`` — the hook script
ends with ``stop:`` plus ``response_variable`` holding ``{"ok": true}``.
``"false"``, ``"0"``, ``"unknown"``, ``1`` and every other non-``True`` value
are ``no_confirmation``, a failure for Repairs, and never clear an
outstanding failure. Errors, timeouts and already-running scripts keep their
own status. A hook that fails, is already running, is stopped externally or
overruns its timeout is recorded and never stops the other hooks — only a
cancellation of the job itself ends the run. A hook that times out (or is cut
short) gets ``script.turn_off`` afterwards (D17) so queued and running runs
are cleared; any script mode is allowed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, split_entity_id
from homeassistant.helpers import entity_registry as er

from .const import HOOK_TURN_OFF_WAIT

STATUS_OK: str = "ok"
STATUS_TIMEOUT: str = "timeout"
STATUS_ERROR: str = "error"
STATUS_SKIPPED: str = "skipped"
STATUS_ALREADY_RUNNING: str = "already_running"
STATUS_NO_CONFIRMATION: str = "no_confirmation"

LOG = logging.getLogger(__name__)


def _job_cancelled() -> bool:
    """Return True when the current task itself is being cancelled.

    Our own ``asyncio.timeout`` converts its expiry to TimeoutError, so a
    CancelledError seen here is either an external cancellation of this job
    (count > 0: re-raise) or a hook-level cancellation such as a script
    stopped from the outside (count == 0: record and continue).
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def async_run_hooks(
    hass: HomeAssistant,
    scripts: list[str],
    *,
    per_hook_timeout: float,
    total_timeout: float | None = None,
    variables: dict[str, Any] | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    started: Callable[[str], None] | None = None,
    abort: Callable[[], bool] | None = None,
    cleanup_state: dict[str, str] | None = None,
    gate: Callable[[str], Awaitable[str]] | None = None,
    on_skip: Callable[[str, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Run scripts in order and return one result dict per script.

    ``total_timeout`` caps the whole run; hooks left when the budget is spent
    are recorded as skipped. ``progress`` is called with each result as soon
    as its hook ends (so a cancelled run keeps partial results) and
    ``started`` with the hook ref before each hook attempt. When ``abort``
    returns True the remaining hooks are recorded as skipped without running:
    post hooks pass ``hass.is_stopping`` so they never continue into shutdown.
    ``cleanup_state`` maps a hook ref to its cleanup status; the timed-out
    hook records there so an outer cancellation handler never issues a second
    turn-off for the same attempt (F1: one cleanup owner per attempt).
    ``gate`` is awaited with each ref immediately before its hook invocation;
    a verdict other than ``"ok"`` skips the hook entirely — no run, no
    result — and ``on_skip`` is called with the ref and verdict so the caller
    can drop its failure and issue (P2/P3: per-hook liveness).
    """
    results: list[dict[str, Any]] = []
    deadline: float | None = None
    if total_timeout is not None:
        deadline = time.monotonic() + total_timeout

    def _record(result: dict[str, Any]) -> None:
        results.append(result)
        if progress is not None:
            progress(result)

    for ref in scripts:
        if gate is not None:
            verdict = await gate(ref)
            if verdict != "ok":
                # Gone or disabled since the run started (P2/P3): skip
                # silently here; the caller drops the failure and issue.
                if on_skip is not None:
                    on_skip(ref, verdict)
                continue
        if abort is not None and abort():
            _record(
                {
                    "script": ref,
                    "status": STATUS_SKIPPED,
                    "error": "aborted: stopping",
                }
            )
            continue
        timeout = per_hook_timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _record(
                    {
                        "script": ref,
                        "status": STATUS_SKIPPED,
                        "error": "total budget exhausted",
                    }
                )
                continue
            timeout = min(timeout, remaining)
        if started is not None:
            started(ref)
        _record(await run_one_hook(hass, ref, timeout, variables, cleanup_state))
    return results


def _script_section_keys(conf: dict[str, Any]) -> set[str] | None:
    """Raw script keys in one config mapping (main config or one package).

    Uses HA's own section discovery (``extract_domain_configs``), so the
    ``script`` section and every labeled ``script <label>`` section count —
    HA's script validator reads all of them via ``config_per_platform``. A
    key counts as present whatever its value is: empty, falsy or invalid
    bodies included. Only absence proves deletion. A null section (e.g. an
    empty ``!include`` file) is valid and contributes no keys — HA's own
    package merge coerces it to empty the same way, as its loader does for
    every falsy top-level value before we ever see it. The walk is fail
    closed: ANY item it cannot read as a script key — a scalar or null
    list item, a nested list, a scalar or number section, anything else —
    returns None so callers keep, never prune. A non-dict list item fails
    HA's own script validation for the whole domain, so a key set that
    skipped it would be incomplete. Only verified valid-empty shapes
    (null sections, empty mappings and lists) contribute no keys. Bodies
    must be mappings too: a null, scalar, list or boolean body fails HA's
    own validation, so it also returns None — in dict sections and in
    list items alike.
    """
    from homeassistant.config import extract_domain_configs

    keys: set[str] = set()
    for key in extract_domain_configs(conf, "script"):
        value = conf[key]
        if value is None:
            continue
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if not isinstance(sub_value, dict):
                    return None
                keys.add(str(sub_key))
            continue
        if isinstance(value, list):
            for item in value:
                if not isinstance(item, dict):
                    return None
                for sub_key, sub_value in item.items():
                    if not isinstance(sub_value, dict):
                        return None
                    keys.add(str(sub_key))
            continue
        return None
    return keys


def _read_config_blocking(
    config_path: str, config_dir: str
) -> tuple[dict[str, Any], dict[str, Any], set[str]] | None:
    """Load the raw config and gather script keys off the event loop (D21).

    File I/O, YAML parsing, section enumeration and core-schema validation
    are all synchronous, so they run here in the executor. Returns the raw
    config, the packages mapping and the key set, or None when uncertain.
    """
    from homeassistant.config import load_yaml_config_file
    from homeassistant.const import CONF_PACKAGES
    from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
    from homeassistant.core_config import CORE_CONFIG_SCHEMA
    from homeassistant.util.yaml.loader import Secrets

    try:
        raw = load_yaml_config_file(config_path, Secrets(Path(config_dir)))
    except Exception:  # noqa: BLE001 - any loader failure means uncertain
        LOG.debug("Restart Hooks: could not read the raw configuration")
        return None
    if not isinstance(raw, dict):
        return None
    keys = _script_section_keys(raw)
    if keys is None:
        LOG.debug("Restart Hooks: script section is not a mapping")
        return None
    # Only a MISSING key means "none": any present value that is not a
    # mapping (null, false, [], a scalar) is invalid, and HA logs a package
    # error and continues — so the picture is uncertain, never a clean prune.
    core = raw.get(HOMEASSISTANT_DOMAIN, {})
    if not isinstance(core, dict):
        LOG.debug("Restart Hooks: homeassistant section is not a mapping")
        return None
    if HOMEASSISTANT_DOMAIN in raw:
        # A misplaced block (e.g. script: indented under homeassistant:) is
        # rejected by HA's full-startup validation, but script.reload only
        # validates the script domain — so the reload can succeed while the
        # key read goes empty or partial. Validate with HA's own core
        # schema (in the executor) so such configs never prune.
        try:
            CORE_CONFIG_SCHEMA(core)
        except Exception:  # noqa: BLE001 - invalid core section, keep
            LOG.debug("Restart Hooks: homeassistant section is invalid")
            return None
    packages = core.get(CONF_PACKAGES, {})
    if not isinstance(packages, dict):
        LOG.debug("Restart Hooks: packages section is not a mapping")
        return None
    for package in packages.values():
        if not isinstance(package, dict):
            # HA's own merge flags or rejects a non-dict package body, so
            # this is uncertain either way — never a clean key set.
            LOG.debug("Restart Hooks: package body is not a mapping")
            return None
        package_keys = _script_section_keys(package)
        if package_keys is None:
            return None
        keys |= package_keys
    return raw, packages, keys


async def _async_script_config_keys(hass: HomeAssistant) -> set[str] | None:
    """Raw script keys from the config and every package, or None if uncertain.

    Positive proof for deletion (D16): the ``script`` domain must be set up
    in this session and a clean read must yield a NON-EMPTY key set that
    lacks the key. Returns None when the config cannot be read (missing
    file, parse error, loader failure), when any package fails to load or
    merge, when a present ``homeassistant:``, ``packages:``, package-body
    or ``script`` section is not a mapping (only a missing key means
    "none"), when a script body is not a mapping, when the ``homeassistant:``
    section fails HA's own core config schema, when the domain is not set
    up, when the key set is empty, or for any other structural surprise —
    callers must treat the script as transient then, never deleted. The
    whole synchronous read (YAML load, section walk, schema validation)
    runs in the executor (D21); only the package merge stays on the loop,
    because it is a coroutine that awaits integration loading
    (requirements, components, platforms). It also enumerates sections with
    HA's own ``extract_domain_configs`` helper (so labeled ``script <label>``
    sections count), and gathers keys from the main config and every raw
    package BEFORE merging (merging can drop falsy values, and a merge
    error invalidates the whole picture). A package load or merge error is
    detected by running HA's own ``merge_packages_config`` on the raw
    config with an error-flagging callback — the same merge HA runs, so
    what it accepts or rejects is exactly what HA accepts or rejects.
    Never call this from the shutdown pre-hook job (Stage 1 time budget):
    at shutdown a missing service is skip-and-keep without proof.
    """
    from homeassistant import config as hass_config
    from homeassistant.config import merge_packages_config

    try:
        read = await hass.async_add_executor_job(
            _read_config_blocking,
            hass.config.path(hass_config.YAML_CONFIG_FILE),
            hass.config.config_dir,
        )
    except Exception:  # noqa: BLE001 - executor failure means uncertain
        LOG.debug("Restart Hooks: config read failed")
        return None
    if read is None:
        return None
    raw, packages, keys = read
    if "script" not in hass.config.components or not keys:
        # Config-based deletion proof needs a live domain AND a non-empty
        # key set. A failed or never-loaded domain, or an empty read
        # (misplaced section, typo'd key, unloaded scripts), proves
        # nothing: callers keep. Deletion still prunes through the
        # registry (entry gone), disablement, or unconfiguration.
        LOG.debug("Restart Hooks: no deletion proof (domain or keys)")
        return None
    flagged: list[tuple[str, str | None, str]] = []

    def _flag_package_error(
        _hass: HomeAssistant,
        pack_name: str,
        comp_name: str | None,
        _config: dict,
        message: str,
    ) -> None:
        flagged.append((pack_name, comp_name, message))

    try:
        await merge_packages_config(
            hass, raw, packages, _log_pkg_error=_flag_package_error
        )
    except Exception:  # noqa: BLE001 - any merge failure means uncertain
        LOG.debug("Restart Hooks: package merge failed")
        return None
    if flagged:
        LOG.debug(
            "Restart Hooks: %d package error(s), treating config as uncertain",
            len(flagged),
        )
        return None
    return keys


def _resolve_hook(hass: HomeAssistant, ref: str) -> tuple[str, str, str | None]:
    """Resolve a configured hook ref to (domain, service, entity_id).

    ``ref`` is a registry id (D15) or, for options migrated from older
    versions, an entity id. Registry lookups survive renames: the service
    name is the script's config key, which never changes. Without a registry
    entry, fall back to the entity object id; ``entity_id`` is None then.
    """
    registry = er.async_get(hass)
    entity_id = er.async_resolve_entity_id(registry, ref)
    if entity_id is not None:
        entry = registry.async_get(entity_id)
        if (
            entry is not None
            and entry.domain == "script"
            and entry.unique_id
        ):
            return "script", entry.unique_id, entity_id
        domain, _, object_id = entity_id.partition(".")
        return domain, object_id, entity_id
    domain, object_id = split_entity_id(ref)
    return domain, object_id, None


def _last_triggered(hass: HomeAssistant, entity_id: str) -> Any:
    """Return the script's last_triggered attribute, or None."""
    state = hass.states.get(entity_id)
    if state is None:
        return None
    return state.attributes.get("last_triggered")


def classify_hook_ref(
    hass: HomeAssistant, ref: str, script_keys: set[str] | None = None
) -> str:
    """Classify a configured hook ref: ``"ok"``, ``"deleted"`` or ``"disabled"``.

    Deletion and disablement are decided by the entity registry: entry gone
    means deleted (D16), ``disabled_by`` set means disabled (D18). The
    service check uses :func:`_resolve_hook` — the same resolution dispatch
    uses — so the two cannot disagree: the service name is the entry's
    ``unique_id`` (the script key) whenever present, falling back to the
    entity object id only when there is no ``unique_id``. A missing service
    with a live, enabled registry entry is transient — a rename or load gap
    (R4), an invalid script body, an unreadable config — and the hook stays
    ``"ok"`` so the failure is kept, not pruned. Only positive proof
    deletes: ``script_keys`` (raw ``script:`` keys from
    :func:`_async_script_config_keys`) is not None and the entry's
    ``unique_id`` is absent from it. Keys cover every script section of the
    main config and of every package (labeled ``script <label>`` sections
    included); a package load or merge error makes the whole read uncertain
    instead. Dispatching a transient hook records an error and keeps the
    failure; only a later success clears it. At shutdown no keys are passed,
    so a missing service is always skip-and-keep there: no pruning, no
    config read.
    """
    registry = er.async_get(hass)
    entity_id = er.async_resolve_entity_id(registry, ref)
    entry = None
    if entity_id is not None:
        entry = registry.async_get(entity_id)
    if entry is None and "." in str(ref):
        entry = registry.async_get(str(ref))
    if entry is None:
        return "deleted"
    if entry.disabled:
        return "disabled"
    try:
        domain, service, _ = _resolve_hook(hass, ref)
    except (ValueError, AttributeError):
        return "deleted"
    if service and hass.services.has_service(domain, service):
        return "ok"
    if (
        script_keys is not None
        and entry.unique_id
        and entry.unique_id not in script_keys
    ):
        # Positive proof the script is gone: the raw config loaded cleanly
        # and the key is absent. An invalid-but-present key, an unreadable
        # config, or any uncertainty keeps the failure instead.
        return "deleted"
    return "ok"


def hook_script_gone(
    hass: HomeAssistant, ref: str, script_keys: set[str] | None = None
) -> bool:
    """Return True when a configured hook ref no longer names a live script.

    Deleted (D16, only with positive config proof) and disabled (D18) hooks
    are pruned from the outstanding map, skipped in both dispatches, and
    never raise: only scripts that still exist can fail.
    See :func:`classify_hook_ref`.
    """
    return classify_hook_ref(hass, ref, script_keys) != "ok"


async def check_hook_dispatch(
    hass: HomeAssistant,
    entry_id: str,
    ref: str,
    script_keys: set[str] | None = None,
) -> str:
    """Gate one hook invocation: ``"ok"``, or why it must not run (S1/R1).

    Under the lifecycle lock, the owner must not be removed, the entry must
    exist, be usable and enabled, and the script ref must resolve to a live
    script. Anything else stops the dispatch: a second hook never starts
    after its entry was removed (P1), unloaded, or disabled by an earlier
    hook (R1). Usable means loaded or still setting up — the startup task
    runs during its own entry's setup, and Stage 1 shutdown jobs run while
    entries are loaded. Disabled entries stay blocked through a reload's
    setup via ``disabled_by``. ``script_keys`` carries the raw config proof
    for deletion; the shutdown job never passes it, so a missing service is
    always skip-and-keep there: no pruning, no config read.
    """
    from . import _owner

    owner = _owner(hass)
    async with owner.lock:
        if owner.removed:
            return "removed"
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return "removed"
        if entry.disabled_by is not None:
            return "disabled"
        if entry.state not in (
            ConfigEntryState.LOADED,
            ConfigEntryState.SETUP_IN_PROGRESS,
        ):
            return "unloaded"
        return classify_hook_ref(hass, ref, script_keys)


async def _async_turn_off_hook(
    hass: HomeAssistant,
    entity_id: str | None,
    timeout: float = HOOK_TURN_OFF_WAIT,
) -> None:
    """Turn off a hook's script after a timeout or cut (D17).

    Clears queued and still-running runs so a timed-out hook cannot act
    later. Bounded wait, counted inside the caller's budget; failures are
    logged, never raised. Non-script hooks and unknown entities are skipped.
    A timed-out hook also turns off runs started by hand: use dedicated
    hook scripts, not shared ones.
    """
    if entity_id is None or "." not in entity_id:
        return
    domain, _, _ = entity_id.partition(".")
    if domain != "script":
        return
    try:
        async with asyncio.timeout(timeout):
            await hass.services.async_call(
                domain, "turn_off", {"entity_id": entity_id}, blocking=True
            )
    except TimeoutError:
        # Best effort: the stop signal was still sent.
        LOG.debug(
            "Restart hook %s turn_off did not finish in %s s", entity_id, timeout
        )
    except asyncio.CancelledError:
        # The caller itself is being cancelled: propagate.
        raise
    except Exception as err:  # noqa: BLE001 - best effort cleanup
        LOG.warning("Restart hook %s turn_off failed: %s", entity_id, err)


async def run_one_hook(
    hass: HomeAssistant,
    ref: str,
    timeout: float,
    variables: dict[str, Any] | None,
    cleanup_state: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run one hook script and wait for it to finish (D12/B3 contract).

    ``cleanup_state`` maps the hook ref to its cleanup status for the outer
    sequence: a timed-out hook records ``STATUS_TIMEOUT`` there before its
    turn-off, so a cancellation handler that fires while the turn-off is in
    flight preserves the timeout result and never issues a second turn-off
    for the same attempt (F1).
    """
    try:
        domain, service, entity_id = _resolve_hook(hass, ref)
    except (ValueError, AttributeError) as err:
        LOG.warning("Restart hook %s is not a valid script entity: %s", ref, err)
        return {"script": ref, "status": STATUS_ERROR, "error": str(err)}
    record_id = entity_id or ref
    if (
        domain == "script"
        and entity_id is not None
        and er.async_get(hass).async_get(entity_id) is None
        and hass.states.get(entity_id) is None
    ):
        # A stale entity id (renamed or deleted script): the service call
        # below would not run anything, and the missing state would read as
        # "already running". Record an honest error instead.
        LOG.warning("Restart hook %s refers to an unknown script", record_id)
        return {"script": record_id, "status": STATUS_ERROR, "error": "script not found"}
    watch_run = domain == "script" and entity_id is not None
    triggered_before = _last_triggered(hass, entity_id) if watch_run else None
    try:
        async with asyncio.timeout(timeout):
            response = await hass.services.async_call(
                domain,
                service,
                dict(variables or {}),
                blocking=True,
                return_response=True,
            )
    except TimeoutError:
        LOG.warning(
            "Restart hook %s timed out after %s seconds and was cancelled",
            record_id,
            timeout,
        )
        # Recorded before the turn-off: if the job budget cancels the wait,
        # the outer handler sees the timeout, preserves the result and
        # skips its own turn-off (F1: one cleanup owner per attempt).
        if cleanup_state is not None:
            cleanup_state[ref] = STATUS_TIMEOUT
        await _async_turn_off_hook(hass, entity_id)
        return {"script": record_id, "status": STATUS_TIMEOUT, "error": "timeout"}
    except asyncio.CancelledError:
        if _job_cancelled():
            raise
        # The hook's own run was cancelled from the outside (e.g. the script
        # was stopped while running): the job itself is fine, continue.
        LOG.warning(
            "Restart hook %s was stopped externally; recording no confirmation",
            record_id,
        )
        return {
            "script": record_id,
            "status": STATUS_NO_CONFIRMATION,
            "error": "stopped externally",
        }
    except Exception as err:  # noqa: BLE001 - one bad hook never stops the others
        LOG.warning("Restart hook %s failed: %s", record_id, err)
        return {"script": record_id, "status": STATUS_ERROR, "error": str(err)}
    if watch_run and _last_triggered(hass, entity_id) == triggered_before:
        # The call returned without starting a run: a single-mode script that
        # is already running. Record it instead of reporting a false ok.
        LOG.warning(
            "Restart hook %s is already running; no new run started", record_id
        )
        return {
            "script": record_id,
            "status": STATUS_ALREADY_RUNNING,
            "error": "already running",
        }
    if isinstance(response, dict) and response.get("ok") is True:
        return {"script": record_id, "status": STATUS_OK}
    LOG.warning(
        "Restart hook %s did not confirm success (response=%r)", record_id, response
    )
    return {
        "script": record_id,
        "status": STATUS_NO_CONFIRMATION,
        "error": "no confirmation",
    }
