"""Unit tests for the restart reason logic (D5, V1)."""

from __future__ import annotations

from custom_components.restart_hooks.const import (
    PHASE_CLEAN,
    PHASE_RUNNING,
    PHASE_SHUTTING_DOWN,
    REASON_FIRST_START,
)
from custom_components.restart_hooks.startup import determine_reason
from custom_components.restart_hooks.store import ShutdownMarker

VERSION = "2026.2.3"


def _clean(boot_timestamp: str | None = "boot-1") -> ShutdownMarker:
    return ShutdownMarker(
        phase=PHASE_CLEAN, version=VERSION, boot_timestamp=boot_timestamp
    )


def test_no_marker_is_first_start() -> None:
    """A missing marker (first install) reports first_start, clean unknown."""
    assert determine_reason(None, VERSION, "boot-1") == (REASON_FIRST_START, None)
    assert determine_reason(None, VERSION, None) == (REASON_FIRST_START, None)


def test_shutting_down_marker_is_unclean() -> None:
    """A marker left by a killed shutdown reports unclean."""
    marker = ShutdownMarker(
        phase=PHASE_SHUTTING_DOWN, version=VERSION, boot_timestamp="boot-1"
    )
    assert determine_reason(marker, VERSION, "boot-1") == ("unclean", False)


def test_running_marker_is_unclean() -> None:
    """A running marker means the previous session crashed mid-run."""
    marker = ShutdownMarker(
        phase=PHASE_RUNNING, version=VERSION, boot_timestamp="boot-1"
    )
    assert determine_reason(marker, VERSION, "boot-1") == ("unclean", False)


def test_unexpected_phase_is_unclean() -> None:
    """A marker phase from the future never looks clean."""
    marker = ShutdownMarker(phase="warp_drive", version=VERSION)
    assert determine_reason(marker, VERSION, "boot-1") == ("unclean", False)


def test_version_change_is_core_update() -> None:
    """A version change reports core_update even when the boot changed too."""
    assert determine_reason(_clean(), "2026.2.4", "boot-1") == ("core_update", True)
    assert determine_reason(_clean(), "2026.2.4", "boot-2") == ("core_update", True)


def test_boot_change_is_host_reboot() -> None:
    """A changed boot timestamp with the same version reports host_reboot."""
    assert determine_reason(_clean(), VERSION, "boot-2") == ("host_reboot", True)


def test_same_boot_is_restart() -> None:
    """Same version and boot timestamp reports restart."""
    assert determine_reason(_clean(), VERSION, "boot-1") == ("restart", True)


def test_unknown_boot_is_restart_or_reboot() -> None:
    """Unknown boot time cannot tell a restart from a reboot."""
    assert determine_reason(_clean(), VERSION, None) == (
        "restart_or_reboot",
        True,
    )
    assert determine_reason(_clean(None), VERSION, "boot-1") == (
        "restart_or_reboot",
        True,
    )
