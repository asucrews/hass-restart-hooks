"""Pytest fixtures for the Restart Hooks integration tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def enable_integration_tests(enable_custom_integrations):  # noqa: ARG001
    """Load this checkout through Home Assistant's custom integration loader."""
    yield
