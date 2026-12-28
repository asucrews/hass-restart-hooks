# Restart Hooks for Home Assistant

Run Home Assistant scripts before every graceful shutdown or restart and after
every startup, without needing a special restart button. Records why Home
Assistant last restarted. A failing hook never blocks a restart, but it always
raises a Repairs issue so it gets fixed.

![release_badge](https://img.shields.io/github/release/asucrews/hass-restart-hooks.svg)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.apache.org/licenses/Apache-2.0)

Status: released (install the current release via HACS). See
[CHANGELOG.md](CHANGELOG.md) for history.

## How it works

- **Pre-restart hooks** run in Stage 1 of shutdown (`hass.async_add_shutdown_job`,
  20 s shared with the native `homeassistant: shutdown` trigger), one at a time
  and in order. Each hook calls the script's own `script.<name>` service with
  `blocking=True`, which waits for the run to finish. The service name is the
  script's config key, so renamed script entities keep working. Each hook has
  its own timeout (default 10 s, max 15 s) and the whole pre run is capped
  (default 15 s, max 15 s) so the shared shutdown window is never eaten up. On
  top of that, a hard 14 s deadline measured from the shutdown job's start
  bounds the whole run including cancellation cleanup, so the job always
  returns by about 15 s; a hook still in flight then is cancelled and recorded
  as `no_confirmation`. A second overlapping shutdown does not start another
  run: it awaits the first job's bounded run and then returns. Stage 1
  performs no storage write at all: the only shutdown write is the `clean`
  marker saved at `EVENT_HOMEASSISTANT_FINAL_WRITE`, so a crash, kill, or
  power loss before that always reads back as unclean. A hook that fails or
  overruns its timeout is cancelled, recorded, and the next hook still runs.
  A timed-out or cut hook's script gets `script.turn_off` afterwards (blocking,
  short bounded wait) so queued and still-running runs are cleared and cannot
  act later; any script mode is allowed. That turn-off stops every run of the
  script, including runs you started by hand, so use dedicated hook scripts
  and never share one with manual use or other automations. A hook whose script is already running
  when its turn comes (single-mode script started elsewhere) is recorded as
  `already_running` and raises a Repairs issue; it does not wait. Keep hook
  scripts short and give them `max_runs` or parallel mode if anything else may
  trigger them.
- **Hook success contract**: a hook is `ok` only if the script call returns a
  service response whose `ok` field is exactly `true`. `"false"`, `"0"`,
  `"unknown"`, `1` and every other non-`true` value is `no_confirmation`, a
  failure for Repairs that never clears an outstanding failure. Anything else
  unconfirmed — no response, an aborted run, a wait that timed out, a run
  stopped mid-way — is also `no_confirmation`; only an error, a timeout or an
  already-running script keeps its own status. So every hook script must
  confirm, as its last step. Do not hand important work off to `script.turn_on`
  or other detached runs from a hook script: the integration only sees the
  called script's own response, so work that continues elsewhere is invisible
  to the confirmation contract:

  ```yaml
  alias: Example pre hook
  sequence:
    - action: light.turn_on
      target:
        entity_id: light.porch
    - variables:
        hook_result:
          ok: true
    - stop: "done"
      response_variable: hook_result
  ```

  ```yaml
  alias: Example post hook
  sequence:
    - action: notify.persistent_notification
      data:
        message: "Started, reason: {{ reason }}, clean: {{ clean }}"
    - variables:
        hook_result:
          ok: true
    - stop: "done"
      response_variable: hook_result
  ```

  (The `reason` / `clean` / `previous_version` variables exist in post-startup
  hooks; pre-restart hooks take no variables.)
- **Restart reason** is worked out at startup from a marker kept in Home
  Assistant storage: a missing marker means the integration was just added
  (`first_start`, clean unknown). A marker left by a killed shutdown means the
  last shutdown was `unclean` (crash, power loss, container kill). Otherwise a
  version change means `core_update` (this also covers downgrades and rollbacks,
  which change the version too), a changed host boot timestamp means
  `host_reboot`, and anything else means `restart` (`restart_or_reboot` when the
  boot time is unknown). The Supervisor may not have reported the host boot time
  yet when startup runs, so the startup sequence retries it for up to 30 s after
  `EVENT_HOMEASSISTANT_STARTED` (post hooks wait for this). Installs without a
  Supervisor never have a boot time and always report `restart_or_reboot` for a
  clean non-update restart.
- **Post-startup hooks** run once per Home Assistant start, after
  `EVENT_HOMEASSISTANT_STARTED`, in order, each with its own timeout (default
  120 s). They receive `reason`, `clean` and `previous_version` as script
  variables. The `restart_hooks_started` event fires with the same data just
  before they run, so automations can use it too. A shutdown that begins first
  suppresses the whole startup sequence (no event, no post hooks). A reload
  that interrupts the startup sequence reschedules only the unfinished work:
  hooks that already completed this session are not re-run. A post hook
  interrupted by the shutdown or an unload is recorded as `no_confirmation`.
  A post hook interrupted by a reload is not retried in that session either:
  it keeps its warning and runs again at the next restart. Reloading the
  integration does not re-run the startup sequence: the last
  reason stands.
- **Repairs issues**: one warning issue per failed hook, cleared only when
  that hook next succeeds — or when you clear it with the issue's fix flow,
  which removes the stored failure. Fix flows are deliberately one-way:
  clearing a warning deletes the stored failure, and it comes back only if
  the hook fails again. Issue ids use the stable entity registry id, so
  renames keep the same issue and a later success clears it; leftovers from
  earlier versions are removed at startup. Outstanding failures are kept in
  Home Assistant storage, not just in the issue registry (integration issues
  do not survive a restart), so every startup re-raises whatever is still
  open. Failures for hooks that are no longer configured, or whose script no
  longer exists — deleted scripts and disabled ones alike — are dropped
  instead of re-raised, and such hooks are skipped in both dispatches (logged,
  never run). Config-based deletion proof needs the script domain to be up
  and a non-empty clean key set that lacks the key; an empty key set never
  proves a deletion. A hook script that is broken or missing — an invalid
  body, an unreadable config, anything uncertain — keeps
  warning until it is fixed, deleted, or removed from the hook list. The Store also persists
  after each completed post hook. Post-hook failures raise their issue as
  soon as that hook ends. Plus one persistent issue after an unclean shutdown,
  which you dismiss. The deletion proof re-runs Home Assistant's own package
  merge on the event loop to detect invalid packages; that merge can load
  integrations and their requirements, just as it does at every startup.
- **Limits**: a hook that disables, unloads or removes the Restart Hooks
  integration stops the run there — later hooks in that run are skipped
  (logged, never run), since their dispatcher is gone with the entry.
  Disabling or removing the integration mid-run is unusual; this just
  documents what happens. (Calling restart/stop from a hook is a separate,
  always-wrong case — see Configuration.)

## Entities

One device, "Restart Hooks", with:

| Entity | Meaning |
| ------ | ------- |
| `sensor.restart_hooks_last_restart_reason` | `first_start`, `restart`, `core_update`, `host_reboot`, `restart_or_reboot` or `unclean` |
| `binary_sensor.restart_hooks_last_shutdown_clean` | On when the previous shutdown was clean; unknown after first install |
| `sensor.restart_hooks_last_pre_hook_status` | `ok`, `failed`, or unknown when nothing ran yet |
| `sensor.restart_hooks_last_post_hook_status` | `ok`, `failed`, or unknown when nothing ran yet |

## Configuration

Add the "Restart Hooks" integration once, then pick the hooks in its Options:

- **Pre-restart scripts / Post-startup scripts**: ordered lists of script
  entities (for example `script.example_pre_hook`). Hooks are stored by entity
  registry id, so renaming a script entity afterwards keeps working. Hooks are
  plain scripts, so blueprint instances work as usual.
- **Never call restart/stop from a hook**: a post-startup hook that restarts or
  stops Home Assistant loops the restart (every start triggers another restart).
  Pre-restart hooks run while the shutdown is already in progress, so stopping
  there cannot do anything useful either. Use the scripts for notifications,
  snapshots, and cleanup only.
- **Timeouts**: per pre-restart hook (default 10 s, max 15 s), total pre-restart
  budget (default 15 s, max 15 s), per post-startup hook (default 120 s, max
  600 s). The hook lists may both be empty; the integration then only records
  the restart reason.

## Installation

Via HACS (Custom repositories): add
`https://github.com/asucrews/hass-restart-hooks` as an Integration repository,
install "Restart Hooks", restart, then add the integration from
Settings > Devices & Services.

## Development

```sh
python -m venv .venv
.venv/bin/pip install "homeassistant==2026.10.4" \
  "pytest-homeassistant-custom-component==0.13.375" pytest pytest-asyncio ruff
.venv/bin/python -m pytest tests -q
.venv/bin/python -m ruff check custom_components tests
```
