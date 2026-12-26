# Restart Hooks for Home Assistant

Run Home Assistant scripts before every graceful shutdown or restart and after
every startup, without needing a special restart button. Records why Home
Assistant last restarted. A failing hook never blocks a restart, but it always
raises a Repairs issue so it gets fixed.

![release_badge](https://img.shields.io/github/release/asucrews/hass-restart-hooks.svg)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.apache.org/licenses/Apache-2.0)

Status: in development, not yet released. See
[CHANGELOG.md](CHANGELOG.md) for progress.

## How it works

- **Pre-restart hooks** run in Stage 1 of shutdown (`hass.async_add_shutdown_job`,
  20 s shared with the native `homeassistant: shutdown` trigger), one at a time
  and in order. Each hook calls the script entity's own `script.<name>` service
  with `blocking=True`, which waits for the run to finish. Each hook has its own
  timeout (default 10 s) and the whole pre run is capped (default 15 s) so the
  shared shutdown window is never eaten up. A hook that fails or overruns its
  timeout is cancelled, recorded, and the next hook still runs.
- **Restart reason** is worked out at startup from a marker kept in Home
  Assistant storage: a missing marker or one left by a killed shutdown means the
  last shutdown was `unclean` (crash, power loss, container kill). Otherwise a
  version change means `core_update`, a changed host boot timestamp means
  `host_reboot`, and anything else means `restart` (`restart_or_reboot` when the
  boot time is unknown).
- **Post-startup hooks** run after `EVENT_HOMEASSISTANT_STARTED`, in order, each
  with its own timeout (default 120 s). They receive `reason`, `clean` and
  `previous_version` as script variables. The `restart_hooks_started` event fires
  with the same data just before they run, so automations can use it too.
- **Repairs issues**: one warning issue per failed hook (`pre_<script>` /
  `post_<script>`), cleared when that hook next succeeds; plus one persistent
  issue after an unclean shutdown, which you dismiss.

## Entities

One device, "Restart Hooks", with:

| Entity | Meaning |
| ------ | ------- |
| `sensor.restart_hooks_last_restart_reason` | `restart`, `core_update`, `host_reboot`, `restart_or_reboot` or `unclean` |
| `binary_sensor.restart_hooks_last_shutdown_clean` | On when the previous shutdown was clean |
| `sensor.restart_hooks_last_pre_hook_status` | `ok`, `failed`, or unknown when nothing ran yet |
| `sensor.restart_hooks_last_post_hook_status` | `ok`, `failed`, or unknown when nothing ran yet |

## Configuration

Add the "Restart Hooks" integration once, then pick the hooks in its Options:

- **Pre-restart scripts / Post-startup scripts**: ordered lists of script
  entities (for example `script.example_pre_hook`). Hooks are plain scripts, so
  blueprint instances work as usual.
- **Timeouts**: per pre-restart hook (default 10 s), total pre-restart budget
  (default 15 s), per post-startup hook (default 120 s).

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
