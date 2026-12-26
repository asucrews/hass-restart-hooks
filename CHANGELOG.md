# Changelog

## 0.1.0 (unreleased)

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
