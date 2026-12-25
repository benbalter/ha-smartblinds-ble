"""Shared fixtures for the SmartBlinds BLE integration tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load the custom integration in every test."""
    yield


@pytest.fixture(autouse=True)
def no_real_bluetooth(mock_bluetooth):
    """Keep Home Assistant's Bluetooth stack off the host, whose sockets are blocked."""
