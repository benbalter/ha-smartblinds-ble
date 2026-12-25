"""Cover platform for SmartBlinds BLE (Tilt roller shades).

Unlike the legacy MySmartBlinds motors, Tilt roller shades report a real
position (0-100%) and battery, so this is a proper position cover with state
read back from the shade -- not an optimistic/assumed-state entity.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_AUTOMATION_SPEED, FULL_SPEED
from .coordinator import SmartBlindsConfigEntry, SmartBlindsCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartBlindsConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the shade cover from a config entry."""
    async_add_entities([SmartBlindsCover(entry.runtime_data)])


class SmartBlindsCover(CoordinatorEntity[SmartBlindsCoordinator], CoverEntity):
    """A position cover for a single Tilt roller shade (0% closed, 100% open)."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_device_class = CoverDeviceClass.SHADE
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.SET_POSITION
    )

    def __init__(self, coordinator: SmartBlindsCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = coordinator.address
        self._attr_device_info = coordinator.device_info

    @property
    def current_cover_position(self) -> int | None:
        data = self.coordinator.data
        return data.position_percent if data else None

    @property
    def is_closed(self) -> bool | None:
        data = self.coordinator.data
        return None if data is None else data.position_percent == 0

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        await self._async_move(int(kwargs[ATTR_POSITION]))

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._async_move(100)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._async_move(0)

    async def _async_move(self, position: int) -> None:
        """Move at full speed for a person, at the configured speed otherwise.

        Home Assistant puts a user on the context of a UI or app action, and none
        on an automation's or another integration's. Cover groups and scenes pass
        the caller's context through.
        """
        if self._context is not None and self._context.user_id is not None:
            speed = FULL_SPEED
        else:
            speed = self.coordinator.config_entry.options.get(CONF_AUTOMATION_SPEED, FULL_SPEED)
        await self.coordinator.async_set_position(position, speed=speed)
