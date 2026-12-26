# Restart Hooks for Home Assistant

Run Home Assistant scripts before every graceful shutdown or restart and after
every startup, without needing a special restart button. Records why Home
Assistant last restarted. A failing hook never blocks a restart, but it always
raises a Repairs issue so it gets fixed.

![release_badge](https://img.shields.io/github/release/asucrews/hass-restart-hooks.svg)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

Status: in development, not yet released. See
[CHANGELOG.md](CHANGELOG.md) for progress.
