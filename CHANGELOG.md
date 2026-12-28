# Changelog

## 0.2.0 (2026-12-27)

New user-visible action: every hook-failure Repairs warning is now
fixable. Confirming the fix removes that hook's stored failure (it comes
back only if the hook fails again); an already-cleared failure aborts the
flow instead. The config key read also runs fully off the event loop now
— only the package merge stays on it, because it awaits integration
loading.

## 0.1.1 (2026-12-27)

Docs plus one log-message wording change; no behavior change.

- README hook examples use `action:` instead of `service:`.
- Reworded the failure log line ("failing", not "still failing", which overstated first failures).

## 0.1.0 (2026-12-27)

First release.

- Pre-restart hooks: ordered scripts run from a Stage 1 shutdown job, each with
  its own timeout plus a 15 s total cap; failures and timeouts are recorded and
  never block the shutdown or the other hooks.
- Restart reason at startup (`restart`, `core_update`, `host_reboot`,
  `restart_or_reboot`, `unclean`) from a storage marker; the session is marked
  running at once so a stale marker can never hide a crash.
- Post-startup hooks after `EVENT_HOMEASSISTANT_STARTED` with `reason`, `clean`
  and `previous_version` variables; `restart_hooks_started` event with the same
  data.
- Repairs issues: one warning per failed hook (cleared on its next success) and
  one persistent issue after an unclean shutdown.
- Status entities: last restart reason, last shutdown clean, last pre/post hook
  status.
- Config flow with a single entry; options flow with ordered pre/post script
  pickers and the three timeouts.
- Pre-review round 1: unloading removes the shutdown job and listeners;
  reloads keep the startup outcome and never re-run post hooks or issues;
  hook services resolve via the entity registry so renames keep working; a
  hook whose script is already running records `already_running`; skipped
  hooks leave issues alone; empty hook lists allowed; pre timeouts capped at
  15 s; first installs report `first_start` with unknown clean state.
- Review round (Codex + second reviewer): hook success contract — a hook is
  `ok` only if the script confirms with an `ok: true` service response,
  anything else is `no_confirmation`; Stage 1 performs no storage write, the
  clean marker is saved at final write, and a hard 14 s budget (about 15 s
  with cleanup) bounds every pre-hook run; outstanding failures persist in
  storage and are re-raised at every startup until the hook succeeds;
  post-hook failures raise at once; hook selections are stored by entity
  registry id (older entity ids migrate on setup); the startup sequence runs
  as an entry background task so unload and removal cancel it, stops early
  once a shutdown starts, and overlapping shutdowns share one pre-hook run;
  hook-level cancellation is recorded without stopping the other hooks.
- Review round 2: `ok` must be exactly `True` (`"false"`, `"0"`, `"unknown"`,
  `1` never confirm and never clear a failure); a hook that names a missing
  script records an error instead of a false `already_running`; timed-out or
  cut hooks get `script.turn_off` so queued and running runs are cleared;
  issue ids use the stable registry id (renames keep the issue, old
  entity-id-based issues are swept); failures for unconfigured or deleted
  scripts are pruned at startup; a shutdown that begins before STARTED runs
  no startup work; a second stop during a pre hook awaits the first job's
  bounded run; a reload interrupting startup reschedules only unfinished
  hooks; the Store persists after each completed post hook and an interrupted
  post hook records `no_confirmation`; storage v1 markers migrate to v2;
  the options form shows entity ids while storing registry ids.
- Review round 3: one turn-off per timed-out hook (a budget cut during
  cleanup no longer issues a second one, the timeout result stands, and the
  whole job returns by the 15 s cap even when turn-off is slow); deleted
  scripts are recognised by their restored placeholder entry and skipped in
  both dispatches, disabled scripts count as removed (D18), and a bare
  registry id that resolves to nothing is pruned too; a reload during the
  shutdown keeps the pending FINAL_WRITE write so the clean marker with the
  pre results is still written exactly once; removal cancels and drains
  pending progress saves and flags the data, so no delayed save recreates a
  deleted marker; v1 migration seeds outstanding failures from legacy failing
  pre results; the issue sweep uses the same ids as the raise path, so a
  just-raised issue is never swept.
