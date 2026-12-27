"""Constants for the Restart Hooks integration."""

from __future__ import annotations

from typing import Final

from homeassistant.const import Platform

DOMAIN: Final = "restart_hooks"

PLATFORMS: Final = [Platform.SENSOR, Platform.BINARY_SENSOR]

# Config and options keys.
CONF_PRE_SCRIPTS: Final = "pre_scripts"
CONF_POST_SCRIPTS: Final = "post_scripts"
CONF_PRE_HOOK_TIMEOUT: Final = "pre_hook_timeout"
CONF_PRE_TOTAL_TIMEOUT: Final = "pre_total_timeout"
CONF_POST_HOOK_TIMEOUT: Final = "post_hook_timeout"

# Timeout defaults (seconds). The pre-run total leaves 5 s of the shared
# 20 s Stage 1 shutdown window for other shutdown work. Pre timeouts are
# capped at 15 s: longer values cannot fit the shared window anyway.
DEFAULT_PRE_HOOK_TIMEOUT: Final = 10.0
DEFAULT_PRE_TOTAL_TIMEOUT: Final = 15.0
DEFAULT_POST_HOOK_TIMEOUT: Final = 120.0
MAX_PRE_HOOK_TIMEOUT: Final = 15.0
MAX_PRE_TOTAL_TIMEOUT: Final = 15.0

# Shutdown job budget (D13): hooks must finish by job start + this, then a
# bounded wait lets an in-flight hook cancel so the job always returns ~15 s.
JOB_HOOK_BUDGET: Final = 14.0
JOB_CLEANUP_WAIT: Final = 1.0
# Bounded wait for script.turn_off after a timed-out or cut hook (D17).
# Best effort: the stop signal is sent at once; only the ack is bounded.
HOOK_TURN_OFF_WAIT: Final = 2.0
# Bounded wait when cancelling a running startup task at shutdown or removal.
STARTUP_CANCEL_WAIT: Final = 1.0
# Bounded wait on removal for in-flight Store writes to finish (including the
# executor write), so the unlink after it cannot be undone by a late write.
# A write held longer than this outlives the removal; the setup gate (R2)
# keeps any replacement entry not-ready until it lands, so it can never
# overwrite the new generation's data (R3).
SAVE_DRAIN_TIMEOUT: Final = 5.0
# After STARTED, retry the Supervisor boot time this long before computing
# the restart reason (N4); post hooks wait for it.
BOOT_RETRY_TIMEOUT: Final = 30.0
BOOT_RETRY_INTERVAL: Final = 1.0

# Marker store identity. Version 2 added the outstanding-failures map.
STORAGE_KEY: Final = "restart_hooks"
STORAGE_VERSION: Final = 2

# Marker phases persisted in the Store across restarts.
PHASE_SHUTTING_DOWN: Final = "shutting_down"
PHASE_CLEAN: Final = "clean"
PHASE_RUNNING: Final = "running"

# Restart reasons reported by sensor.restart_hooks_last_restart_reason.
REASON_RESTART: Final = "restart"
REASON_CORE_UPDATE: Final = "core_update"
REASON_HOST_REBOOT: Final = "host_reboot"
REASON_RESTART_OR_REBOOT: Final = "restart_or_reboot"
REASON_UNCLEAN: Final = "unclean"
REASON_FIRST_START: Final = "first_start"

# Event fired with the restart data before the post hooks run.
EVENT_RESTART_HOOKS_STARTED: Final = "restart_hooks_started"
